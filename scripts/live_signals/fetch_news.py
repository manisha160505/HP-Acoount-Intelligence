#!/usr/bin/env python3
"""Monthly Live Signals news refresh for the HP 220 accounts.

Implements the client's final process document
(HP_220_News_and_Live_Signals_Pipeline_Final_process.docx) and replaces their
earlier 12_news_announcements_fetch.py. Output is one google_news.csv per
account, in the columns the platform already reads, plus publication_date.

Per account, in this order:

  1. Search    Exa (meaning-based query per topic group, last 12 months) and
               Google News RSS (English, plus the account's local language).
  2. Triage    Gemini drops results that are plainly about another company or
               off-topic, from the headline alone, before anything is paid for
               per article.
  3. Resolve   Google News links are opaque redirects. Follow them; if that
               does not reach the publisher, find the article on Exa by its
               headline. Failing both, the Google link is kept.
  4. Fill gaps Topic groups with nothing kept: search the company's own site
               (Exa, restricted to its domain), then Google Search through
               Gemini. Results go through the same checks as everything else.
  5. Validate  Gemini, per article: right company, parent vs subsidiary, event
               date and publication date, article supports the headline, topic.
  6. Links     Every kept URL is opened. Broken links are replaced by a working
               supporting link or the item is dropped.
  7. Merge     Last month's file is merged in, reports of the same event become
               one row (other links kept in supporting_urls), and anything whose
               event is older than 12 months is dropped.

What it deliberately does NOT do, because the platform already does it on the
next regeneration (recent_news_signals.py): the 365-day gate, headline
de-duplication, translation, scoring and the "Implication for HP". Doing them
here would pay for Gemini twice.

Nothing is uploaded. Loading the files and regenerating is a separate step
(see the PR description), so a run can be reviewed before it reaches the site.

Keys come from the backend settings (hp-backend/.env or the environment):
EXA_API_KEY, and the Gemini/Vertex settings the platform already uses.

Usage:
    python scripts/live_signals/fetch_news.py --accounts MAZDA_MOTOR_CORPORATION
    python scripts/live_signals/fetch_news.py --all
    python scripts/live_signals/fetch_news.py --all --previous-run live_signals_runs/run_<last month>

Outputs (under --out, default live_signals_runs/run_<UTC timestamp>/):
    <slug>/google_news.csv      the file to upload for that account
    <slug>/dropped.csv          every rejected candidate and why
    <slug>/raw/*.json           raw API responses
    run_report.csv / .json      per account: counts, empty topics, errors, cost
"""
from __future__ import annotations

import argparse
import csv
import difflib
import json
import os
import re
import sys
import time
import threading
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote_plus, urlsplit, urlunsplit

import requests

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
sys.path.insert(0, str(HERE))
# The backend's code, for its settings and model client: hp-backend/src in a
# checkout, /app/src inside the backend image (how the monthly job runs it).
for _src in (os.environ.get("LIVE_SIGNALS_BACKEND_SRC", ""), REPO / "hp-backend" / "src", Path("/app/src")):
    if _src and Path(_src, "app", "config").is_dir():
        sys.path.insert(0, str(_src))
        break

from hp_news_keywords import PERIPHERAL_AREAS, area_keywords  # noqa: E402

HTTP_TIMEOUT = 45
WINDOW_DAYS = 365
UA = {"User-Agent": "Mozilla/5.0 (compatible; HP220-LiveSignals/1.0)"}

# The 14 columns of the existing google_news export, then what this script adds.
OUT_COLUMNS = [
    "company_name", "website_domain", "company_linkedin_url", "news_announcements",
    "event_headline", "event_url", "event_date", "event_type", "signal_categories",
    "matched_keywords", "event_summary", "source_publisher", "relevance_confidence",
    "coverage_depth_events_per_account_last_12mo",
    "publication_date", "supporting_urls", "belongs_to", "link_status", "found_by",
]

# ---------------------------------------------------------------------------
# Topics
# ---------------------------------------------------------------------------

# The 31 topics, searched as 12 groups: one Exa query per topic would be 31
# calls per account for results that overlap heavily. Every kept article is
# tagged back to one of the 31 topics, so an empty topic is still visible.
TOPIC_GROUPS = {
    "ai": ("AI, generative AI and machine learning initiatives, investments or partnerships",
           ["ai_genai_ml_initiatives"]),
    "expansion": ("business expansion: new markets, offices, headquarters, factories, plants, warehouses, stores, branches or business units",
                  ["geographic_business_expansion", "office_workplace_expansion",
                   "facility_manufacturing_expansion", "retail_expansion",
                   "business_unit_capability_expansion"]),
    "infrastructure": ("data centre, cloud or IT infrastructure investment and capital expenditure plans",
                       ["data_centre_it_infrastructure_expansion", "capex_growth_investment"]),
    "hiring": ("hiring drives, recruitment and workforce growth",
               ["hiring_workforce_expansion"]),
    "corporate_finance": ("funding, financing, acquisitions, mergers, joint ventures and financial results",
                          ["funding_financing", "m_a_joint_ventures", "financial_performance"]),
    "launches_partnerships": ("new product or service launches and strategic technology partnerships",
                              ["product_service_launch", "strategic_technology_partnerships"]),
    "digital": ("digital transformation, IT modernisation, technology adoption and workplace transformation or hybrid work",
                ["digital_it_transformation", "technology_adoption_investment",
                 "workplace_transformation"]),
    "procurement": ("technology procurement, tenders, RFPs, contract awards and IT vendor changes",
                    ["procurement_sourcing", "technology_contract_vendor_changes"]),
    "leadership": ("executive, IT or procurement leadership appointments and changes",
                   ["it_digital_leadership_change", "procurement_leadership_change",
                    "executive_leadership_change"]),
    "risk_esg": ("cybersecurity incidents or investment, regulatory compliance and sustainability or ESG programmes",
                 ["cybersecurity_security_investment", "regulatory_compliance", "sustainability_esg"]),
    "hp_devices": ("PC or laptop refresh, AI PCs, Windows 11 migration, workstations, monitors, docks and accessories",
                   ["pcs_and_device_modernization", "workstations_and_advanced_computing",
                    "displays_and_accessories"]),
    "hp_print_collab": ("printing and document digitisation, video conferencing and meeting rooms, 3D printing and additive manufacturing",
                        ["printers_and_document_solutions", "poly_and_collaboration",
                         "3d_printing_and_additive_manufacturing"]),
}
TOPIC_TO_GROUP = {t: g for g, (_, topics) in TOPIC_GROUPS.items() for t in topics}
assert set(TOPIC_TO_GROUP) == set(PERIPHERAL_AREAS), "every client topic must sit in one group"

# Topic -> event_type: a fixed table, never a model guess (F3). Every value
# here is a key of recent_news_signals.GOOGLE_NEWS_TYPE_MAP, which turns it
# into one of the dashboard's six categories; "other" is not used, because the
# platform shows it as "Strategic" by default rather than by decision.
TOPIC_EVENT_TYPE = {
    "ai_genai_ml_initiatives": "product",
    "geographic_business_expansion": "expansion",
    "office_workplace_expansion": "expansion",
    "facility_manufacturing_expansion": "expansion",
    "retail_expansion": "expansion",
    "data_centre_it_infrastructure_expansion": "product",
    "capex_growth_investment": "earnings",
    "hiring_workforce_expansion": "hiring",
    "funding_financing": "funding",
    "m_a_joint_ventures": "m&a",
    "business_unit_capability_expansion": "expansion",
    "product_service_launch": "launch",
    "digital_it_transformation": "product",
    "technology_adoption_investment": "product",
    "workplace_transformation": "product",
    "procurement_sourcing": "procurement",
    "technology_contract_vendor_changes": "vendor_change",
    "it_digital_leadership_change": "leadership",
    "procurement_leadership_change": "leadership",
    "executive_leadership_change": "leadership",
    "financial_performance": "earnings",
    "strategic_technology_partnerships": "partnership",
    "cybersecurity_security_investment": "security",
    "regulatory_compliance": "regulatory",
    "sustainability_esg": "esg",
    "pcs_and_device_modernization": "product",
    "workstations_and_advanced_computing": "product",
    "displays_and_accessories": "product",
    "printers_and_document_solutions": "product",
    "poly_and_collaboration": "product",
    "3d_printing_and_additive_manufacturing": "product",
}
assert set(TOPIC_EVENT_TYPE) == set(PERIPHERAL_AREAS)

# Google News edition per account country. English everywhere, plus the local
# language where the local press does not write in English.
RSS_EDITIONS = {
    "JP": ("ja", "JP", "JP:ja"), "KR": ("ko", "KR", "KR:ko"), "TH": ("th", "TH", "TH:th"),
    "VN": ("vi", "VN", "VN:vi"), "ID": ("id", "ID", "ID:id"),
}
ENGLISH_EDITIONS = {
    "AU": ("en-AU", "AU", "AU:en"), "NZ": ("en-NZ", "NZ", "NZ:en"), "SG": ("en-SG", "SG", "SG:en"),
    "MY": ("en-MY", "MY", "MY:en"), "PH": ("en-PH", "PH", "PH:en"), "IN": ("en-IN", "IN", "IN:en"),
}

# List prices for the run report (USD). Exa reports its own cost per call.
GEMINI_IN_PER_M = 0.30
GEMINI_OUT_PER_M = 2.50
GROUNDED_PER_1K = 35.0

# Decided 1 Dec 2026: at most USD 2 per account per run (see Meter.over_cap).
COST_CAP_USD = 2.0


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def now() -> datetime:
    return datetime.now(timezone.utc)


def clean(value) -> str:
    text = "" if value is None else str(value).strip()
    return "" if text.lower() in {"none", "nan", "null", "n/a"} else text


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")[:80] or "item"


def iso_date(value) -> str:
    """YYYY-MM-DD from the date shapes the sources use, else ""."""
    text = clean(value)
    if not text:
        return ""
    # Every date is the UTC calendar date (F7): RSS "GMT", offsets and ISO
    # timestamps are converted, so one event is not a day apart across sources.
    for fmt in ("%a, %d %b %Y %H:%M:%S %Z", "%a, %d %b %Y %H:%M:%S %z"):
        try:
            dt = datetime.strptime(text, fmt)
            return (dt.astimezone(timezone.utc) if dt.tzinfo else dt).date().isoformat()
        except ValueError:
            pass
    if re.match(r"\d{4}-\d{2}-\d{2}T", text):
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            return (dt.astimezone(timezone.utc) if dt.tzinfo else dt).date().isoformat()
        except ValueError:
            pass
    m = re.match(r"(\d{4}-\d{2}-\d{2})", text)
    return m.group(1) if m else ""


_TRACKING = re.compile(r"^(utm_|fbclid|gclid|ocid|cmpid|ref$|source$|src$)", re.I)


def norm_url(url: str) -> str:
    """For duplicate detection only: no scheme, www, fragment, tracking
    parameters or trailing slash. The rest of the query is kept: some sites
    tell articles apart only by it (articleView.html?idxno=...)."""
    try:
        p = urlsplit(url.strip())
    except ValueError:
        return url.strip().lower()
    host = p.netloc.lower().removeprefix("www.")
    query = "&".join(sorted(q for q in p.query.split("&") if q and not _TRACKING.match(q)))
    return urlunsplit(("", host, p.path.rstrip("/"), query, "")).lower()


def norm_title(title: str) -> str:
    title = re.sub(r"\s+-\s+[^-]{2,40}$", "", title or "")  # " - Publisher" suffix
    return re.sub(r"\W+", " ", title).strip().casefold()


def similar(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, norm_title(a), norm_title(b)).ratio()


def is_google_news(url: str) -> bool:
    return "news.google.com" in (url or "")


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False, default=str), encoding="utf-8")


def write_csv(path: Path, rows: list[dict], columns: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8-sig") as fh:
        w = csv.DictWriter(fh, fieldnames=columns, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({c: r.get(c, "") for c in columns})


# ---------------------------------------------------------------------------
# Cost and error accounting, per account
# ---------------------------------------------------------------------------

class Meter:
    def __init__(self):
        self.exa_calls = 0
        self.exa_usd = 0.0
        self.rss_calls = 0
        self.gemini_calls = 0
        self.gemini_in = 0
        self.gemini_out = 0
        self.grounded_calls = 0
        self.errors: list[str] = []
        self.lock = threading.Lock()
        self.cap_usd = COST_CAP_USD
        self.capped = False

    def add(self, **counts) -> None:
        with self.lock:
            for key, value in counts.items():
                setattr(self, key, getattr(self, key) + value)

    def total_usd(self) -> float:
        return self.exa_usd + self.gemini_usd() + self.grounded_usd()

    def over_cap(self) -> bool:
        """F11: once an account has spent its cap, no further searching. What
        was already found is still validated, so the overshoot is that only."""
        if self.cap_usd and self.total_usd() >= self.cap_usd:
            if not self.capped:
                self.capped = True
                print("    cap of USD %.2f reached: no further searching" % self.cap_usd, flush=True)
            return True
        return False

    def gemini_usd(self) -> float:
        return (self.gemini_in * GEMINI_IN_PER_M + self.gemini_out * GEMINI_OUT_PER_M) / 1e6

    def grounded_usd(self) -> float:
        return self.grounded_calls * GROUNDED_PER_1K / 1000

    def error(self, msg: str) -> None:
        print("    ! " + msg, flush=True)
        self.errors.append(msg[:300])


# ---------------------------------------------------------------------------
# Sources
# ---------------------------------------------------------------------------

class Exa:
    URL = "https://api.exa.ai/search"

    def __init__(self, api_key: str, meter: Meter, raw_dir: Path):
        self.key, self.meter, self.raw = api_key, meter, raw_dir

    def search(self, name: str, query: str, *, since: str, num: int = 10,
               include_domains: list[str] | None = None, news_only: bool = True,
               text_chars: int = 2500) -> list[dict]:
        payload = {"query": query, "type": "auto", "numResults": num,
                   "startPublishedDate": since + "T00:00:00.000Z",
                   "contents": {"text": {"maxCharacters": text_chars}}}
        if news_only:
            payload["category"] = "news"
        if include_domains:
            payload["includeDomains"] = include_domains
        if self.meter.over_cap():
            return []  # F11: this account has spent its budget; keep what we have
        self.meter.add(exa_calls=1)
        r, body = None, {}
        for attempt in range(4):
            try:
                r = requests.post(self.URL, headers={"x-api-key": self.key}, json=payload,
                                  timeout=HTTP_TIMEOUT)
                body = r.json() if r.content else {}
            except (requests.RequestException, ValueError) as exc:
                if attempt == 3:
                    self.meter.error("exa %s: %s" % (name, exc))
                    return []
                time.sleep(5 * (attempt + 1))
                continue
            # F12: rate limit or a passing server error - wait and ask again.
            if r.status_code == 429 or r.status_code >= 500:
                time.sleep(10 * (attempt + 1))
                continue
            break
        if r is None:
            return []
        write_json(self.raw / ("exa_%s.json" % slug(name)), {"request": payload, "status": r.status_code, "body": body})
        if not r.ok:
            self.meter.error("exa %s: HTTP %s %s" % (name, r.status_code, str(body)[:200]))
            return []
        self.meter.add(exa_usd=float(((body.get("costDollars") or {}).get("total")) or 0))
        out = []
        for item in body.get("results") or []:
            out.append({
                "title": clean(item.get("title")),
                "url": clean(item.get("url")),
                "published": iso_date(item.get("publishedDate")),
                "publisher": urlsplit(clean(item.get("url"))).netloc.removeprefix("www."),
                "text": clean(item.get("text")),
            })
        time.sleep(0.25)
        return out


# Google News RSS has no published limit and blocks bursts with HTTP 429. One
# request per second across all accounts running in parallel.
_RSS_LOCK = threading.Lock()
_RSS_LAST = [0.0]


def _rss_pace() -> None:
    with _RSS_LOCK:
        wait = _RSS_LAST[0] + 1.0 - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _RSS_LAST[0] = time.monotonic()


def google_news_rss(query: str, edition: tuple[str, str, str], meter: Meter, raw_path: Path) -> list[dict]:
    hl, gl, ceid = edition
    url = "https://news.google.com/rss/search?q=%s&hl=%s&gl=%s&ceid=%s" % (quote_plus(query), hl, gl, ceid)
    meter.add(rss_calls=1)
    text = ""
    for attempt in range(3):
        _rss_pace()
        try:
            r = requests.get(url, headers=UA, timeout=HTTP_TIMEOUT)
        except requests.RequestException as exc:
            meter.error("rss %r: %s" % (query[:60], exc))
            return []
        if r.status_code == 429 or r.status_code >= 500:
            time.sleep(20 * (attempt + 1))
            continue
        if not r.ok:
            meter.error("rss %r: HTTP %s" % (query[:60], r.status_code))
            return []
        text = r.text
        break
    raw_path.parent.mkdir(parents=True, exist_ok=True)
    raw_path.write_text(text, encoding="utf-8")
    try:
        channel = ET.fromstring(text).find("channel") if text else None
    except ET.ParseError:
        return []
    out = []
    for item in (channel.findall("item") if channel is not None else []):
        source = item.find("source")
        desc = re.sub(r"<[^>]+>", " ", clean(item.findtext("description")))
        out.append({
            "title": clean(item.findtext("title")),
            "url": clean(item.findtext("link")),
            "published": iso_date(item.findtext("pubDate")),
            "publisher": clean(source.text) if source is not None else "",
            "text": " ".join(desc.split()),
        })
    return out


def follow_redirect(url: str) -> tuple[str, int | str]:
    """Final URL and status after redirects, without downloading the body."""
    try:
        r = requests.get(url, headers=UA, timeout=(10, 20), allow_redirects=True, stream=True)
        r.close()
        return r.url, r.status_code
    except requests.RequestException as exc:
        return url, type(exc).__name__


# ---------------------------------------------------------------------------
# Gemini
# ---------------------------------------------------------------------------

class Gemini:
    """JSON calls through the platform's own client, so the provider, model and
    retries are exactly what the dashboard uses. Grounded search goes to the
    native endpoint: the OpenAI-compatible one has no Google Search tool."""

    def __init__(self, meter: Meter):
        from app.config.settings import settings
        from app.core.llm import create_completion, get_openai_client
        self.settings, self.create, self.meter = settings, create_completion, meter
        self.client = get_openai_client()
        if self.client is None:
            raise SystemExit("No Gemini key configured in hp-backend settings")

    def json(self, system: str, user: str) -> dict | None:
        self.meter.add(gemini_calls=1)
        for attempt in range(3):
            try:
                resp = self.create(self.client, model=self.settings.chat_model,
                                   response_format={"type": "json_object"}, temperature=0.1,
                                   messages=[{"role": "system", "content": system},
                                             {"role": "user", "content": user}],
                                   **self.settings.llm_request_extra)
            except Exception as exc:  # noqa: BLE001 - one bad batch must not stop the run
                self.meter.error("gemini: %s" % exc)
                return None
            usage = getattr(resp, "usage", None)
            if usage:
                self.meter.add(gemini_in=getattr(usage, "prompt_tokens", 0) or 0,
                               gemini_out=getattr(usage, "completion_tokens", 0) or 0)
            content = ((resp.choices or [None])[0].message.content if resp.choices else "") or ""
            parsed = parse_json(content)
            if parsed:
                return parsed
        self.meter.error("gemini: unreadable JSON after 3 attempts")
        return None

    def grounded(self, prompt: str) -> tuple[str, list[dict]]:
        s = self.settings
        model = s.GEMINI_MODEL_NAME.split("/")[-1]
        if s.llm_provider == "vertex":
            url = ("https://aiplatform.googleapis.com/v1/projects/%s/locations/%s/publishers/google/models/%s:generateContent"
                   % (s.VERTEX_PROJECT.strip(), (s.VERTEX_LOCATION or "global").strip(), model))
            tool = {"googleSearch": {}}
        else:
            url = "https://generativelanguage.googleapis.com/v1beta/models/%s:generateContent" % model
            tool = {"google_search": {}}
        if self.meter.over_cap():
            return "", []
        self.meter.add(grounded_calls=1)
        try:
            r = requests.post(url, headers={"x-goog-api-key": s.llm_api_key}, timeout=120, json={
                "contents": [{"role": "user", "parts": [{"text": prompt}]}], "tools": [tool],
                "generationConfig": {"temperature": 0.1}})
            body = r.json()
        except (requests.RequestException, ValueError) as exc:
            self.meter.error("grounded search: %s" % exc)
            return "", []
        if not r.ok:
            self.meter.error("grounded search: HTTP %s %s" % (r.status_code, str(body)[:200]))
            return "", []
        usage = body.get("usageMetadata") or {}
        self.meter.add(gemini_in=usage.get("promptTokenCount", 0),
                       gemini_out=usage.get("candidatesTokenCount", 0) + usage.get("thoughtsTokenCount", 0))
        cand = (body.get("candidates") or [{}])[0]
        text = "".join(p.get("text", "") for p in (cand.get("content") or {}).get("parts", []))
        chunks = [c.get("web", {}) for c in (cand.get("groundingMetadata") or {}).get("groundingChunks", [])]
        return text, chunks


def parse_json(content: str) -> dict | None:
    content = (content or "").strip()
    m = re.search(r"\{.*\}", content, re.S)
    if not m:
        return None
    try:
        value = json.loads(m.group(0))
    except ValueError:
        return None
    return value if isinstance(value, dict) and value else None


ACCOUNT_BRIEF = """Account: {name}
Website domain: {domain}
Country: {country}
Group: {group} (role of this account in the group: {role})"""

TRIAGE_SYSTEM = """You screen news search results for a B2B sales intelligence platform.
For each numbered result decide, from the headline and snippet only, whether it could be a real news item about the account named below (or about its group, when the account is part of one).
Reject only when it is clearly NOT about this organisation (a different company with a similar name, a passing mention in a list, a stock-price ticker page, a job board listing, an unrelated topic). When in doubt, keep it: a later step reads the full article.
Return JSON: {"keep": [numbers to keep], "reject": {"<number>": "short reason"}}"""

VALIDATE_SYSTEM = """You validate news items for a B2B sales intelligence platform that sells HP PCs, workstations, displays, printers, Poly collaboration and 3D printing. You follow these rules exactly.

COMPANY MAPPING: the item must be about the account itself, judged by name, domain, country and business context. Reject companies with similar names.
PARENT / SUBSIDIARY: if the item is about the account's parent or a sister company, keep it ONLY when it explicitly covers this account (for example a group-wide rollout that names all subsidiaries, or names this country/unit). A parent's local event (e.g. a new warehouse in another country) does not belong to a subsidiary. For a parent account, news about a subsidiary may be kept when it is material to the group.
SOURCE ACCURACY: the article text must support the headline and the event. If the text is missing or does not support it, reject.
DATES: give event_date (when the event happened or was announced) and publication_date (when this article was published). The "Published" value given with each item comes from search-engine metadata and is OFTEN WRONG (it is sometimes simply the day the page was crawled). Take dates from the ARTICLE TEXT: a dateline, a stated date, or unmistakable context. Set date_basis to "article_text" when the event date is stated in or clearly implied by the article text, or "metadata_only" when the only date you have is the "Published" value. A date printed at the top of a web page that equals today is usually the website's clock, not the article's date - do not use it. Check that the content fits the date: an article describing something that happened years ago (e.g. it mentions an acquisition from 2009 as "last week") is old even if its metadata or page header says today. event_date is never in the future: for something announced now that takes effect later (an appointment starting next year, a plant opening in 2028), event_date is the announcement date. A recent article about an old event is NOT a new event: if the event happened before {cutoff}, reject with reason "old_event". If no event date can be determined at all, reject with reason "no_date".
RELEVANCE: judge meaning and context, not keyword presence. The account must be the MAIN subject of the event, doing or announcing something itself; an article about another company, a regulator, the economy or an industry in which the account is only mentioned is rejected (reason not_relevant). The item must be a concrete business development (initiative, investment, expansion, hiring, funding, M&A, launch, transformation, procurement, leadership change, results, partnership, security incident, compliance or ESG programme, or a device/print/collaboration/3D printing project). Rejected: opinion and analysis pieces, columns and op-eds (including pieces written by the account's own executives), podcast or video episodes, stock or share-price commentary, interest-rate and market forecasts, listicles, product reviews, generic industry articles, multi-company roundups where several companies are covered side by side (e.g. "ANZ, NAB, Commonwealth and Macquarie pouring billions into India"), and routine customer notices (rate or fee changes, terms updates, scam warnings to customers, service outages). Use reason "not_relevant" for all of these.
TOPIC: choose exactly one topic key from this list: {topics}
EVIDENCE: copy ONE sentence from the article text, character for character, that states the event. Do not translate, shorten or paraphrase it. If no sentence in the text states the event, reject with reason "unsupported".
SUMMARY: one or two factual sentences in English using only facts in the article. No HP recommendation, no speculation.

Return JSON: {{"items": [{{"n": <number>, "keep": true/false, "reason": "<if rejected: wrong_company | parent_not_subsidiary | unsupported | old_event | no_date | not_relevant | duplicate>", "belongs_to": "account | parent_group_wide | subsidiary", "topic": "<topic key>", "event_date": "YYYY-MM-DD", "date_basis": "article_text | metadata_only", "publication_date": "YYYY-MM-DD or empty", "headline": "<clear English headline>", "evidence": "<verbatim sentence>", "summary": "<factual summary>", "confidence": "High | Medium | Low"}}]}}"""

# Before paying to find an article's text, the same rules on what is already
# known (headline, outlet, date, snippet): most rejections - wrong company,
# parent-only news, old events, off-topic - need no article text. In the first
# test 151 of 211 candidates were rejected this way only after their text had
# been looked up.
PRECHECK_NOTE = """

PRE-CHECK MODE: the full article text is NOT available yet, only the headline, outlet, date and a snippet. Do not reject for missing text or for "unsupported". Reject only when the headline and snippet already show: wrong_company, parent_not_subsidiary, old_event, or not_relevant. When in doubt, keep."""

MERGE_SYSTEM ="""You group news items that report the SAME underlying event (same company, same announcement or occurrence), even when headlines differ, articles come from different outlets or languages, or they appear a few days or weeks apart. Examples of the SAME event: "ANZ creates chief AI role", "ANZ poaches first AI chief Kai Yang from HSBC" and "ANZ Banking Group finds AI chief"; "ANZ to commence external audit tender process" and "ANZ launches tender for new external audit provider"; "ANZ NZ CEO to retire; Ben Kelleher to take over" and "ANZ NZ names Ben Kelleher as next CEO". Different events about the same topic (two separate hires, an acquisition being announced and later completed) are NOT the same event.
Return JSON: {"groups": [[ids of items that are the same event], ...]} containing only groups with two or more ids."""

FALLBACK_PROMPT = """Search the web for news from the last 12 months (since {since}) about {name} ({domain}, {country}) on these topics: {topics}.
Only report real, specific events about this organisation, each with the date and the publishing outlet. If you find nothing for a topic, skip it.
Answer with JSON only: {{"items": [{{"headline": "...", "date": "YYYY-MM-DD", "outlet": "...", "topic_hint": "..."}}]}}"""


# ---------------------------------------------------------------------------
# The pipeline for one account
# ---------------------------------------------------------------------------

def account_brief(acc: dict) -> str:
    return ACCOUNT_BRIEF.format(name=acc["display_name"], domain=acc["domain"], country=acc["country"],
                                group=acc.get("parent_child_group") or acc.get("global_parent") or "none",
                                role=acc.get("parent_child_role") or "standalone")


def local_names(gem: Gemini, acc: dict) -> dict:
    """Search names: short English name and, for local-language editions, the
    name the local press uses. Gemini's knowledge, checked only by whether the
    searches then find the account - a wrong alias finds nothing."""
    out = gem.json(
        "You give the names a company is referred to by in news. JSON only.",
        account_brief(acc) + "\n\nReturn JSON: {\"english_name\": \"short name as used in English news, e.g. 'Mazda' or 'ANZ'\", "
        "\"local_names\": [\"name(s) in the local language and script used by local press, max 2, empty list if the local press uses the English name\"]}")
    out = out or {}
    english = clean(out.get("english_name")) or acc["search_name"]
    locs = [clean(x) for x in (out.get("local_names") or []) if clean(x)][:2]
    return {"english": english, "local": locs}


def collect(acc: dict, names: dict, exa: Exa, meter: Meter, raw: Path, since: str, num: int) -> list[dict]:
    cands: list[dict] = []
    country = acc["country"]
    english_edition = ENGLISH_EDITIONS.get(country, ("en-US", "US", "US:en"))
    name = names["english"]
    for gkey, (desc, topics) in TOPIC_GROUPS.items():
        query = "%s (%s) news about %s" % (acc["display_name"], acc["domain"], desc)
        for c in exa.search(gkey, query, since=since, num=num):
            cands.append({**c, "found_by": "exa", "group_hint": gkey})
        kws = []
        for t in topics:
            kws.extend(area_keywords(t)[:4])
        rss_q = '"%s" (%s) when:1y' % (name, " OR ".join('"%s"' % k for k in kws[:10]))
        for c in google_news_rss(rss_q, english_edition, meter, raw / ("rss_en_%s.xml" % gkey)):
            cands.append({**c, "found_by": "google_news_rss", "group_hint": gkey})
    # Local press: the name alone; Gemini tags the topic later.
    if country in RSS_EDITIONS:
        for i, local in enumerate(names["local"]):
            for c in google_news_rss('"%s" when:1y' % local, RSS_EDITIONS[country], meter,
                                     raw / ("rss_local_%d.xml" % i)):
                cands.append({**c, "found_by": "google_news_rss_local", "group_hint": ""})
    return cands


def dedupe_candidates(cands: list[dict]) -> list[dict]:
    """Exact duplicates only (same URL, or same headline). Same-event merging
    happens after validation, when the content is known."""
    seen_url, seen_title, out = set(), set(), []
    # Exa first: it carries the article text and the publisher URL.
    for c in sorted(cands, key=lambda c: 0 if c["found_by"] == "exa" else 1):
        u, t = norm_url(c["url"]), norm_title(c["title"])
        if not c["url"] or not t or u in seen_url or t in seen_title:
            continue
        seen_url.add(u)
        seen_title.add(t)
        out.append(c)
    # An RSS item whose headline matches an Exa result is the same article.
    exa_titles = [c["title"] for c in out if c["found_by"] == "exa"]
    return [c for c in out if c["found_by"] == "exa"
            or not any(similar(c["title"], t) > 0.85 for t in exa_titles)]


def triage(gem: Gemini, acc: dict, cands: list[dict], dropped: list[dict]) -> list[dict]:
    kept = []
    for start in range(0, len(cands), 40):
        batch = cands[start:start + 40]
        lines = ["%d. %s | %s | %s" % (i, c["title"], c["publisher"], c["text"][:200].replace("\n", " "))
                 for i, c in enumerate(batch)]
        res = gem.json(TRIAGE_SYSTEM, account_brief(acc) + "\n\nResults:\n" + "\n".join(lines))
        if res is None:
            kept.extend(batch)  # never lose candidates to a failed call
            continue
        keep = {int(x) for x in res.get("keep", []) if str(x).isdigit()}
        reasons = res.get("reject") or {}
        for i, c in enumerate(batch):
            if i in keep or str(i) not in reasons:
                kept.append(c)
            else:
                dropped.append({**c, "stage": "triage", "reason": clean(reasons.get(str(i)))})
    return kept


def resolve(c: dict, exa: Exa, since: str) -> dict:
    """Publisher URL and article text for a Google News / grounded result."""
    url = c["url"]
    if url and (is_google_news(url) or "grounding-api-redirect" in url):
        final, _ = follow_redirect(url)
        if final and not is_google_news(final) and "grounding-api-redirect" not in final:
            c = {**c, "url": final}
    if c.get("text") and len(c["text"]) > 300 and not is_google_news(c["url"]):
        return c
    # Find the article itself on Exa by its headline: gives the publisher URL
    # and the text needed to check the article supports the headline.
    # F4: a second, looser attempt with the outlet's name, accepting a hit from
    # that outlet with a close headline. Unresolved links are marked at the
    # link check, never passed off as checked.
    title = re.sub(r"\s+-\s+[^-]{2,40}$", "", c["title"])
    attempts = [(title, 0.75)]
    if c.get("publisher"):
        attempts.append(("%s %s" % (title, c["publisher"]), 0.6))
    for n, (query, threshold) in enumerate(attempts):
        for hit in exa.search("resolve%d_%s" % (n, slug(title)[:40]), query, since=since, num=3, news_only=False):
            score = similar(hit["title"], c["title"])
            same_outlet = c.get("publisher") and slug(c["publisher"])[:6] in slug(hit["url"])
            if score >= 0.75 or (score >= threshold and same_outlet):
                return {**c, "url": hit["url"], "text": hit["text"] or c.get("text", ""),
                        "published": c["published"] or hit["published"],
                        "publisher": c["publisher"] or hit["publisher"]}
    return c


def looks_like_filename(text: str) -> bool:
    """A page title that is only its file name, e.g. '00_0779795703807.htm'."""
    return bool(re.fullmatch(r"[\w.\-]+\.(?:html?|pdf|aspx?|php)", (text or "").strip(), re.I))


def needs_text(c: dict) -> bool:
    return is_google_news(c["url"]) or "grounding-api-redirect" in (c["url"] or "") \
        or not c["url"] or len(c.get("text") or "") <= 300


def norm_text(text: str) -> str:
    """For checking a quote is verbatim: same characters, ignoring whitespace
    runs and typographic quote/dash variants that copying tends to change."""
    table = str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"',
                           "–": "-", "—": "-", " ": " ", "​": ""})
    return " ".join((text or "").translate(table).split()).casefold()


def is_verbatim(sentence: str, text: str) -> bool:
    s = norm_text(sentence)
    return len(s) >= 15 and s in norm_text(text)


def metadata_date_suspect(c: dict, run_date: str) -> bool:
    """Search-engine dates that cannot be trusted on their own (F1): missing,
    or the day of the run / the day before - a crawl date, not a news date.
    Google News dates come from the publisher feed and are kept."""
    if (c.get("found_by") or "").startswith("google_news"):
        return False
    published = c.get("published") or ""
    if not published:
        return True
    yesterday = (datetime.fromisoformat(run_date) - timedelta(days=1)).date().isoformat()
    return published >= yesterday


def _judge(gem: Gemini, system: str, acc: dict, batch: list[dict]) -> dict[int, dict]:
    parts = []
    for i, c in enumerate(batch):
        parts.append("### %d\nHeadline: %s\nPublisher: %s\nPublished (search metadata, may be wrong): %s\nURL: %s\nArticle text:\n%s"
                     % (i, c["title"], c["publisher"], c["published"] or "unknown", c["url"],
                        (c.get("text") or "(no article text available)")[:2500]))
    res = gem.json(system, account_brief(acc) + "\nToday (UTC): %s\n\n" % now().date().isoformat()
                   + "\n\n".join(parts))
    verdicts = {}
    for v in (res or {}).get("items") or []:
        try:
            verdicts[int(v.get("n"))] = v
        except (TypeError, ValueError):
            continue
    return verdicts


EVIDENCE_SYSTEM = """For each numbered article, copy ONE sentence from its text, character for character, that states the event in the headline. Do not translate, shorten or paraphrase. If no sentence states it, return "".
Return JSON: {"items": [{"n": <number>, "evidence": "<sentence or empty>"}]}"""


def validate(gem: Gemini, acc: dict, cands: list[dict], cutoff: str, dropped: list[dict],
             precheck: bool = False) -> list[dict]:
    """Full validation, or with precheck=True a first pass on the headline and
    snippet that returns the surviving candidates unchanged."""
    system = VALIDATE_SYSTEM.format(cutoff=cutoff, topics=", ".join(PERIPHERAL_AREAS))
    if precheck:
        system += PRECHECK_NOTE
    today = now().date().isoformat()
    batch_size = 15 if precheck else 8
    stage = "precheck" if precheck else "validate"

    # Verdicts. Items the model skipped or failed on are sent again, twice, in
    # smaller batches (F5): a model hiccup must not drop a row.
    verdicts: dict[int, dict] = {}
    todo = list(range(len(cands)))
    for size in (batch_size, 4, 1):
        if not todo:
            break
        for start in range(0, len(todo), size):
            ids = todo[start:start + size]
            got = _judge(gem, system, acc, [cands[i] for i in ids])
            for local, v in got.items():
                if 0 <= local < len(ids):
                    verdicts[ids[local]] = v
        todo = [i for i in todo if i not in verdicts]
        if precheck:
            break  # an unchecked candidate still gets the full validation

    kept, need_evidence = [], []
    for i, c in enumerate(cands):
        v = verdicts.get(i)
        if v is None:
            if precheck:
                kept.append(c)
            else:
                dropped.append({**c, "stage": stage, "reason": "not_checked (model error after retries)"})
            continue
        if not v.get("keep"):
            dropped.append({**c, "stage": stage, "reason": clean(v.get("reason")) or "rejected"})
            continue
        if precheck:
            kept.append(c)
            continue

        event_date = iso_date(v.get("event_date"))
        publication_date = iso_date(v.get("publication_date")) or c["published"]
        # F1: a date that rests only on untrustworthy search metadata is no date.
        suspect = metadata_date_suspect(c, today)
        if clean(v.get("date_basis")) != "article_text" and suspect:
            dropped.append({**c, "stage": stage, "reason": "date_unconfirmed (only search metadata)"})
            continue
        # A page crawled today that "happened" today is the riskiest case: news
        # sites print today's date in their header, which the model can take
        # for the article's date (the sample's 2010 ANZ hiring story, dated
        # 30 Nov 2026). Real news of the day also arrives through Google News,
        # whose dates come from the publisher, so nothing true is lost.
        yesterday = (now() - timedelta(days=1)).date().isoformat()
        if suspect and event_date and event_date >= yesterday:
            dropped.append({**c, "stage": stage, "reason": "date_unconfirmed (crawl date, not the article's)"})
            continue
        if event_date and event_date > today:
            # A future effective date: the announcement is the event.
            event_date = publication_date if publication_date and publication_date <= today else today
        # F7: an event cannot be reported before it happens; a one-day gap is
        # a timezone difference between the article and its metadata.
        if event_date and publication_date and event_date > publication_date:
            event_date = publication_date
        if not event_date:
            dropped.append({**c, "stage": stage, "reason": "no_date"})
            continue
        if event_date < cutoff:
            dropped.append({**c, "stage": stage, "reason": "old_event"})
            continue
        topic = clean(v.get("topic"))
        if topic not in PERIPHERAL_AREAS:
            topic = next(iter(TOPIC_GROUPS.get(c.get("group_hint") or "", ("", [""]))[1]), "") or "product_service_launch"
        headline = clean(v.get("headline")) or c["title"]
        if looks_like_filename(headline):
            headline = c["title"] if not looks_like_filename(c["title"]) else clean(v.get("summary"))[:140]
        item = {**c, "topic": topic, "event_date": event_date, "publication_date": publication_date,
                "headline": headline, "evidence": clean(v.get("evidence")),
                "summary": clean(v.get("summary")),
                "belongs_to": clean(v.get("belongs_to")) or "account",
                "confidence": clean(v.get("confidence")) or "Medium"}
        if is_verbatim(item["evidence"], c.get("text") or ""):
            kept.append(item)
        else:
            need_evidence.append(item)

    # F6: every row carries a sentence that really is in the article. Ask once
    # more for the ones whose quote did not match; drop what still has none.
    for start in range(0, len(need_evidence), 6):
        batch = need_evidence[start:start + 6]
        res = gem.json(EVIDENCE_SYSTEM, "\n\n".join(
            "### %d\nHeadline: %s\nArticle text:\n%s" % (i, it["headline"], (it.get("text") or "")[:2500])
            for i, it in enumerate(batch))) or {}
        quotes = {}
        for q in res.get("items") or []:
            try:
                quotes[int(q.get("n"))] = clean(q.get("evidence"))
            except (TypeError, ValueError):
                continue
        for i, it in enumerate(batch):
            quote = quotes.get(i, "")
            if is_verbatim(quote, it.get("text") or ""):
                kept.append({**it, "evidence": quote})
            else:
                dropped.append({**it, "title": it["headline"], "stage": stage,
                                "reason": "no_evidence (no sentence in the article states it)"})
    return kept


def pmap(fn, items: list, workers: int = 6) -> list:
    """fn over items on a few threads, results in input order. The work is
    waiting on HTTP, so threads are enough."""
    if len(items) < 2:
        return [fn(x) for x in items]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(fn, items))


def check_and_validate(gem: Gemini, exa: Exa, acc: dict, cands: list[dict], since: str,
                       dropped: list[dict]) -> list[dict]:
    """Candidates without article text are pre-checked on what is known, and
    only the survivors are looked up (an Exa call each) before the full check."""
    ready = [c for c in cands if not needs_text(c)]
    pending = validate(gem, acc, [c for c in cands if needs_text(c)], since, dropped, precheck=True)
    resolved = [c for c in pmap(lambda c: resolve(c, exa, since), pending) if c["url"]]
    return validate(gem, acc, ready + resolved, since, dropped)


def fallback(gem: Gemini, exa: Exa, acc: dict, names: dict, empty_groups: list[str], since: str,
             num: int) -> list[dict]:
    """Official website first, then Google Search through Gemini."""
    cands = []
    desc = "; ".join(TOPIC_GROUPS[g][0] for g in empty_groups)
    site = acc["domain"]
    for c in exa.search("site_" + slug(site), "%s announcements: %s" % (names["english"], desc),
                        since=since, num=num, include_domains=[site], news_only=False):
        cands.append({**c, "found_by": "company_website", "group_hint": ""})
    text, chunks = gem.grounded(FALLBACK_PROMPT.format(
        since=since, name=acc["display_name"], domain=site, country=acc["country"], topics=desc))
    items = (parse_json(text) or {}).get("items") or []
    for it in items[:15]:
        headline = clean(it.get("headline"))
        if not headline:
            continue
        # The model's own URLs are not trusted; the article is located by headline.
        url = ""
        for ch in chunks:
            if ch.get("title") and clean(it.get("outlet")).lower() in ch.get("title", "").lower():
                url = ch.get("uri", "")
                break
        cands.append({"title": headline, "url": url, "published": iso_date(it.get("date")),
                      "publisher": clean(it.get("outlet")), "text": "", "found_by": "google_search_gemini",
                      "group_hint": ""})
    return cands


def check_link(url: str) -> str:
    """F5: only "page not found" (404/410) is broken. Anything else that is not
    a success - a refused method, a blocked bot, a server error, a timeout -
    says nothing about the article and is "unverified", and the row is kept."""
    if is_google_news(url):
        return "google news link (publisher link not found)"
    final, status = follow_redirect(url)
    if status == 405 or status == 400:
        # Some servers refuse a streamed request; ask once more, plainly.
        # Streamed and closed unread: a plain GET downloads the whole body,
        # which hung a test run on one large file.
        try:
            r = requests.get(url, headers={**UA, "Accept": "text/html"}, timeout=(10, 20),
                             allow_redirects=True, stream=True)
            status = r.status_code
            r.close()
        except requests.RequestException as exc:
            status = type(exc).__name__
    if isinstance(status, int):
        if status < 400:
            return "ok"
        if status in (404, 410):
            return "broken (HTTP %s)" % status
        if status in (401, 403, 429, 999):
            return "unverified (site blocks automated checks)"
        return "unverified (HTTP %s)" % status
    return "unverified (%s)" % status


def read_previous(path: Path, cutoff: str) -> list[dict]:
    """Last month's validated rows, still inside the 12-month window."""
    if not path.exists():
        return []
    rows = []
    with path.open(encoding="utf-8-sig") as fh:
        for r in csv.DictReader(fh):
            d = iso_date(r.get("event_date"))
            if d and d >= cutoff and clean(r.get("event_headline")):
                rows.append(r)
    return rows


def _same_event_groups(gem: Gemini, items: list[dict], ids: list[int]) -> list[list[int]]:
    """One model call over a small set of items; groups in the caller's ids."""
    if len(ids) < 2:
        return []
    lines = ["%d | %s | %s | %s" % (n, items[i]["event_date"], items[i]["headline"], items[i].get("summary", "")[:160])
             for n, i in enumerate(ids)]
    res = gem.json(MERGE_SYSTEM, "Items:\n" + "\n".join(lines)) or {}
    groups = []
    for group in res.get("groups") or []:
        local = sorted({int(x) for x in group if str(x).isdigit() and int(x) < len(ids)})
        if len(local) > 1:
            groups.append([ids[n] for n in local])
    return groups


def merge_events(gem: Gemini, items: list[dict]) -> list[dict]:
    """One row per event; the other reports become supporting links.

    In small batches: one call over 145 items came back unreadable and merged
    nothing (Kansai Electric, test run of 1 Dec). First within each topic
    group, where most duplicates sit; then across topics over date windows
    (reports of one event are close in date). Groups found by either pass are
    joined."""
    if len(items) < 2:
        return items
    parent = list(range(len(items)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    batches: list[list[int]] = []
    by_group: dict[str, list[int]] = {}
    for i, it in enumerate(items):
        by_group.setdefault(TOPIC_TO_GROUP.get(it.get("topic"), ""), []).append(i)
    for ids in by_group.values():
        ids.sort(key=lambda i: items[i]["event_date"])
        batches += [ids[k:k + 40] for k in range(0, len(ids), 30)]
    by_date = sorted(range(len(items)), key=lambda i: items[i]["event_date"])
    batches += [by_date[k:k + 40] for k in range(0, len(by_date), 30)]
    for ids in batches:
        for group in _same_event_groups(gem, items, ids):
            for other in group[1:]:
                parent[find(other)] = find(group[0])

    clusters: dict[int, list[int]] = {}
    for i in range(len(items)):
        clusters.setdefault(find(i), []).append(i)
    merged_into: dict[int, int] = {}
    for ids in clusters.values():
        if len(ids) < 2:
            continue
        # Representative: a working publisher link with article evidence, then earliest.
        rank = sorted(ids, key=lambda i: (items[i].get("link_status") != "ok", not items[i].get("evidence"),
                                          is_google_news(items[i]["url"]), items[i]["event_date"]))
        for other in rank[1:]:
            merged_into[other] = rank[0]
    out = []
    for i, it in enumerate(items):
        if i in merged_into:
            continue
        support = [items[j]["url"] for j, k in merged_into.items() if k == i]
        support += [u for u in (it.get("supporting_urls") or "").split(" | ") if u]
        out.append({**it, "supporting_urls": " | ".join(dict.fromkeys(u for u in support if u != it["url"]))})
    return final_dedupe(out)


def final_dedupe(items: list[dict]) -> list[dict]:
    """F2: the last word, after every source and last month's rows are merged.
    One row per link and per headline, whatever the model grouped; the later
    copy's links are kept as supporting links."""
    by_key: dict[str, dict] = {}
    out: list[dict] = []
    for it in items:
        keys = [k for k in ("u:" + norm_url(it["url"]) if it.get("url") else "",
                            "t:" + norm_title(it["headline"])) if len(k) > 2]
        first = next((by_key[k] for k in keys if k in by_key), None)
        if first is None:
            out.append(it)
            for k in keys:
                by_key[k] = it
            continue
        extra = [it["url"]] + [u for u in (it.get("supporting_urls") or "").split(" | ") if u]
        have = [u for u in (first.get("supporting_urls") or "").split(" | ") if u]
        first["supporting_urls"] = " | ".join(dict.fromkeys(
            u for u in have + extra if u and norm_url(u) != norm_url(first["url"])))
    return out


def to_row(acc: dict, it: dict) -> dict:
    topic = it["topic"]
    return {
        "company_name": acc["display_name"],
        "website_domain": acc["domain"],
        "company_linkedin_url": acc.get("linkedin_url", ""),
        # Shown on the card as the evidence sentence: verbatim article text only.
        "news_announcements": it.get("evidence", ""),
        "event_headline": it["headline"],
        "event_url": it["url"],
        "event_date": it["event_date"],
        "event_type": TOPIC_EVENT_TYPE[topic],
        "signal_categories": topic,
        "matched_keywords": TOPIC_TO_GROUP[topic],
        "event_summary": it.get("summary", ""),
        "source_publisher": it.get("publisher", ""),
        "relevance_confidence": it.get("confidence", ""),
        "publication_date": it.get("publication_date", ""),
        "supporting_urls": it.get("supporting_urls", ""),
        "belongs_to": it.get("belongs_to", ""),
        "link_status": it.get("link_status", ""),
        "found_by": it.get("found_by", ""),
    }


def from_previous(r: dict) -> dict:
    topic = clean(r.get("signal_categories"))
    return {"headline": clean(r.get("event_headline")), "url": clean(r.get("event_url")),
            "event_date": iso_date(r.get("event_date")),
            "publication_date": iso_date(r.get("publication_date")),
            "topic": topic if topic in PERIPHERAL_AREAS else "",
            "evidence": clean(r.get("news_announcements")), "summary": clean(r.get("event_summary")),
            "publisher": clean(r.get("source_publisher")), "confidence": clean(r.get("relevance_confidence")),
            "supporting_urls": clean(r.get("supporting_urls")), "belongs_to": clean(r.get("belongs_to")),
            "link_status": clean(r.get("link_status")), "found_by": "previous_run"}


def run_account(acc: dict, args, out_root: Path, exa_key: str) -> dict:
    meter = Meter()
    meter.cap_usd = args.cap_usd
    acc_dir = out_root / acc["account_slug"]
    raw = acc_dir / "raw"
    exa = Exa(exa_key, meter, raw)
    gem = Gemini(meter)
    since = (now() - timedelta(days=WINDOW_DAYS)).date().isoformat()
    dropped: list[dict] = []
    started = time.time()

    names = local_names(gem, acc)
    print("  %s names: %s / local %s" % (acc["account_slug"], names["english"], names["local"]), flush=True)

    cands = collect(acc, names, exa, meter, raw, since, args.max_results)
    found_counts = {}
    for c in cands:
        found_counts[c["found_by"]] = found_counts.get(c["found_by"], 0) + 1
    cands = dedupe_candidates(cands)
    after_dedupe = len(cands)
    cands = triage(gem, acc, cands, dropped)
    after_triage = len(cands)
    print("  %s candidates %s -> %d unique -> %d after triage" % (acc["account_slug"], found_counts, after_dedupe, after_triage), flush=True)

    kept = check_and_validate(gem, exa, acc, cands, since, dropped)

    covered = {TOPIC_TO_GROUP[k["topic"]] for k in kept}
    empty_groups = [g for g in TOPIC_GROUPS if g not in covered]
    fallback_found = 0
    if empty_groups and not args.skip_fallback:
        extra = fallback(gem, exa, acc, names, empty_groups, since, args.max_results)
        known = {norm_url(k["url"]) for k in kept} | {norm_title(k["title"]) for k in kept}
        extra = [c for c in extra if norm_url(c["url"]) not in known and norm_title(c["title"]) not in known]
        new = check_and_validate(gem, exa, acc, extra, since, dropped)
        fallback_found = len(new)
        kept.extend(new)
        covered = {TOPIC_TO_GROUP[k["topic"]] for k in kept}

    # Links: a broken link is replaced by a working supporting one, else dropped.
    if not args.skip_link_check:
        for k, status in zip(kept, pmap(lambda k: check_link(k["url"]), kept)):
            k["link_status"] = status
        bad = [k for k in kept if k["link_status"].startswith("broken")]
        for k in bad:
            dropped.append({**k, "title": k["headline"], "stage": "link_check", "reason": k["link_status"]})
        kept = [k for k in kept if not k["link_status"].startswith("broken")]

    # Last month's validated rows, for the rolling 12 months. Only rows this
    # script wrote are carried (they have a topic from the 31): the earlier
    # one-off export was never validated, so the first monthly run starts clean.
    previous, ignored_previous = [], 0
    if args.previous_run:
        for r in read_previous(Path(args.previous_run) / acc["account_slug"] / "google_news.csv", since):
            p = from_previous(r)
            if p["topic"]:
                previous.append(p)
            else:
                ignored_previous += 1
    combined = merge_events(gem, kept + previous)
    combined.sort(key=lambda it: it["event_date"], reverse=True)
    rows = [to_row(acc, it) for it in combined]
    for r in rows:
        r["coverage_depth_events_per_account_last_12mo"] = str(len(rows))

    write_csv(acc_dir / "google_news.csv", rows, OUT_COLUMNS)
    write_csv(acc_dir / "dropped.csv", [{"stage": d.get("stage"), "reason": d.get("reason"),
                                        "found_by": d.get("found_by"), "title": d.get("title") or d.get("headline"),
                                        "url": d.get("url"), "published": d.get("published")} for d in dropped],
              ["stage", "reason", "found_by", "title", "url", "published"])

    topics_covered = sorted({it["topic"] for it in combined if it.get("found_by") != "previous_run"})
    reasons: dict[str, int] = {}
    for d in dropped:
        key = "%s:%s" % (d.get("stage"), (d.get("reason") or "")[:40])
        reasons[key] = reasons.get(key, 0) + 1
    report = {
        "account_slug": acc["account_slug"],
        "account_name": acc["display_name"],
        "country": acc["country"],
        "search_names": "%s | %s" % (names["english"], ", ".join(names["local"])),
        "candidates_found": json.dumps(found_counts),
        "unique_candidates": after_dedupe,
        "after_triage": after_triage,
        "kept_new": len(kept),
        "found_by_fallback": fallback_found,
        "carried_from_previous": len(previous),
        "previous_rows_ignored_unvalidated": ignored_previous,
        "rows_written": len(rows),
        "dropped_by_reason": json.dumps(dict(sorted(reasons.items(), key=lambda kv: -kv[1]))),
        "topic_groups_still_empty": ", ".join(g for g in TOPIC_GROUPS if g not in covered),
        "topics_covered_new": len(topics_covered),
        "links_not_verified": sum(1 for k in kept if k.get("link_status", "").startswith("unverified")),
        "google_news_links_kept": sum(1 for k in kept if is_google_news(k["url"])),
        "exa_calls": meter.exa_calls,
        "exa_usd": round(meter.exa_usd, 4),
        "rss_calls": meter.rss_calls,
        "gemini_calls": meter.gemini_calls,
        "gemini_tokens_in": meter.gemini_in,
        "gemini_tokens_out": meter.gemini_out,
        "gemini_usd": round(meter.gemini_usd(), 4),
        "grounded_calls": meter.grounded_calls,
        "grounded_usd": round(meter.grounded_usd(), 4),
        "total_usd": round(meter.total_usd(), 4),
        "capped": "yes" if meter.capped else "no",
        "minutes": round((time.time() - started) / 60, 1),
        "errors": len(meter.errors),
        "error_samples": " || ".join(meter.errors[:5]),
    }
    write_json(acc_dir / "report.json", report)
    return report


# ---------------------------------------------------------------------------

def read_accounts(path: Path) -> list[dict]:
    with path.open(encoding="utf-8-sig") as fh:
        rows = list(csv.DictReader(fh))
    for r in rows:
        # The account's own name, as in the existing google_news files. Not the
        # PredictLeads name: for 63 accounts it is one generic word ("Health",
        # "Defence", "Tech"), which would search for the wrong thing entirely.
        name = clean(r.get("account_name"))
        r["display_name"] = name
        r["search_name"] = re.sub(r"\s+(corporation|limited|ltd\.?|inc\.?|berhad|plc|pte)$", "",
                                  name, flags=re.I).strip()
        r["domain"] = clean(r.get("domain")).removeprefix("https://").removeprefix("http://").strip("/")
        r["country"] = clean(r.get("country")).upper()
    return [r for r in rows if r["domain"]]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    pick = ap.add_mutually_exclusive_group(required=True)
    pick.add_argument("--accounts", nargs="+", help="account slugs, as in _ACCOUNTS.csv")
    pick.add_argument("--all", action="store_true")
    # The account list is client data and is not in the repository; on the
    # server it is placed once and named by LIVE_SIGNALS_ACCOUNTS_FILE.
    ap.add_argument("--accounts-file", default=os.environ.get(
        "LIVE_SIGNALS_ACCOUNTS_FILE", str(REPO / "220 account split csv" / "_ACCOUNTS.csv")))
    ap.add_argument("--previous-run", default="",
                    help="last month's run folder (<run>/<slug>/google_news.csv), merged for the rolling 12 months")
    ap.add_argument("--out", default="")
    ap.add_argument("--max-results", type=int, default=10, help="Exa results per query")
    ap.add_argument("--skip-fallback", action="store_true")
    ap.add_argument("--skip-link-check", action="store_true")
    ap.add_argument("--workers", type=int, default=5, help="accounts processed at the same time")
    ap.add_argument("--cap-usd", type=float, default=COST_CAP_USD,
                    help="stop searching for an account once it has cost this much (0 = no cap)")
    args = ap.parse_args()
    # Local-language names (Japanese, Thai, Korean...) are printed; Windows
    # writes a redirected stdout in cp1252, which cannot encode them.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    from app.config.settings import settings
    exa_key = (settings.EXA_API_KEY or os.environ.get("EXA_API_KEY", "")).strip()
    if not exa_key:
        raise SystemExit("EXA_API_KEY is not set (hp-backend/.env or environment)")

    accounts = read_accounts(Path(args.accounts_file))
    if args.accounts:
        wanted = set(args.accounts)
        missing = wanted - {a["account_slug"] for a in accounts}
        if missing:
            raise SystemExit("Unknown account slugs: %s" % ", ".join(sorted(missing)))
        accounts = [a for a in accounts if a["account_slug"] in wanted]

    out_root = Path(args.out) if args.out else REPO / "live_signals_runs" / now().strftime("run_%Y%m%dT%H%M%SZ")
    out_root.mkdir(parents=True, exist_ok=True)
    print("Writing to %s" % out_root, flush=True)

    reports: list[dict] = []
    lock = threading.Lock()

    def one(numbered):
        i, acc = numbered
        print("[%d/%d] %s (%s)" % (i, len(accounts), acc["display_name"], acc["country"]), flush=True)
        try:
            rep = run_account(acc, args, out_root, exa_key)
        except Exception as exc:  # noqa: BLE001 - one account must not stop the month's run
            rep = {"account_slug": acc["account_slug"], "account_name": acc["display_name"],
                   "country": acc["country"], "errors": 1, "error_samples": "FAILED: %s" % exc}
            print("  %s FAILED: %s" % (acc["account_slug"], exc), flush=True)
        print("  %s -> %s rows, %s new, cost USD %s, errors %s" % (
            acc["account_slug"], rep.get("rows_written"), rep.get("kept_new"), rep.get("total_usd"),
            rep.get("errors")), flush=True)
        with lock:
            reports.append(rep)
            write_json(out_root / "run_report.json", reports)

    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        list(pool.map(one, enumerate(accounts, 1)))
    order = {a["account_slug"]: n for n, a in enumerate(accounts)}
    reports.sort(key=lambda r: order.get(r["account_slug"], 0))

    cols = list(dict.fromkeys(k for r in reports for k in r))
    write_csv(out_root / "run_report.csv", reports, cols)
    failed = [r["account_slug"] for r in reports if str(r.get("error_samples", "")).startswith("FAILED")]
    total = sum(float(r.get("total_usd") or 0) for r in reports)
    print("Done: %d accounts, %d failed, measured cost USD %.2f (Gemini at list price)" % (
        len(reports), len(failed), total), flush=True)
    if failed:
        print("FAILED accounts: %s" % ", ".join(failed), flush=True)
        sys.exit(2)  # non-zero so a scheduler can alert


if __name__ == "__main__":
    main()
