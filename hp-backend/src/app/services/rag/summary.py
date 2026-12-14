"""My Accounts: one row per account the user can open, for the consolidated view.

Each row is read from the committed widgets, as the dashboard reads them: the
urgency score through `urgency_of` (none when withheld), the HP plays from the
Opportunity Map in their dashboard order, each with its products and first
piece of account evidence, and the latest Live Signal. A page hidden for an
account (config/account_overrides.yaml) contributes nothing.

Evidence sources: the client asked (Dec) for the evidence to be clickable, using
the links the dashboard already shows. The play's evidence keeps no link of its
own, so a news quote is matched back to its item in the account's News &
Signals feed and given that item's link, chosen as the dashboard chooses it
(resolved link first) and dropped when the link check found it dead. Every
piece of evidence also names the dashboard page that shows its dataset.
"""

import re

from bson import ObjectId

from app.config import account_overrides
from app.core.deps import is_admin
from app.services.hp import link_health
from app.services.regen import store as widget_store

PLAYS_PER_ACCOUNT = 2
_COUNTRY = re.compile(r"\s+-\s+([A-Z]{2})$")
_COUNTRIES = {"SG": "Singapore", "AU": "Australia", "NZ": "New Zealand", "JP": "Japan",
              "KR": "South Korea", "MY": "Malaysia", "TH": "Thailand", "ID": "Indonesia",
              "PH": "Philippines", "VN": "Vietnam", "IN": "India", "HK": "Hong Kong",
              "TW": "Taiwan", "CN": "China"}
# The Opportunity Map's category labels, as the product filter shows them.
CATEGORY_LABELS = {"PC": "PCs", "PRINT": "Print", "POLY": "Poly", "WORKSTATION": "Workstations",
                   "3D": "3D", "DAAS": "Device as a Service"}
# The dashboard page that shows each evidence dataset (?feature=<key>).
_PAGE_OF_DATASET = {"technographics": "tech_landscape", "firmographics": "executive_dashboard",
                    "hp_category_intent": "intent_demand_signals",
                    "intent_score": "intent_demand_signals"}
_NEWS_PAGE = "recent_news_signals"
_NEWS_TEXT_FIELDS = ("headline", "raw_headline", "evidence_sentence")
MIN_CONTAINED_QUOTE = 20


def my_accounts(db, user: dict) -> list:
    """The active accounts the user may open: every one for an admin, the
    assigned ones for a seller (the same rule as /accounts/user-list)."""
    query: dict = {"status": "active"}
    if not is_admin(user["role"]):
        query["_id"] = {"$in": [ObjectId(a) for a in user.get("account_ids") or []
                                if ObjectId.is_valid(a)]}
    return list(db["accounts"].find(query, {"name": 1}).sort("name", 1))


def _data(widget, name, key, feature) -> dict:
    if not widget or widget.get("status") not in ("available", "partial"):
        return {}
    if account_overrides.is_hidden(name, feature):
        return {}
    return account_overrides.masked(name, key, widget.get("data") or {}) or {}


def _key(text) -> str:
    return " ".join(str(text or "").split()).lower()


def _link(signal: dict) -> str:
    """The link the News & Signals page opens for this item."""
    for f in ("resolved_source_url", "resolved_url", "source_url", "url"):
        u = str(signal.get(f) or "").strip()
        if u:
            return u if u.lower().startswith(("http://", "https://")) else ""
    return ""


def _news_links(news: dict) -> dict:
    """Headline / evidence sentence -> (link, publisher) for the account's news."""
    out: dict = {}
    for s in news.get("signals") or []:
        if not isinstance(s, dict) or not _link(s):
            continue
        for f in _NEWS_TEXT_FIELDS:
            if _key(s.get(f)):
                out.setdefault(_key(s.get(f)), (_link(s), str(s.get("source_publisher") or "")))
    return out


def _find(links: dict, quote) -> tuple | None:
    """The news item a quote came from: the same text, else the item whose
    text contains it. The Opportunity Map trims what it quotes (a " | RNZ"
    suffix dropped, "3,500" cut at the comma), so an exact match alone misses
    them; a quote too short to identify an item is not matched by containment."""
    q = _key(quote)
    if not q:
        return None
    if q in links:
        return links[q]
    if len(q) < MIN_CONTAINED_QUOTE:
        return None
    return next((v for k, v in links.items() if q in k), None)


def _page(ev: dict) -> str:
    ds = str(ev.get("dataset") or "")
    return _NEWS_PAGE if "news" in ds else _PAGE_OF_DATASET.get(ds, "")


def _evidence(play: dict, links: dict) -> dict | None:
    """The play's evidence to show: the first one with an article link, else
    the first one at all (as before)."""
    shown = [ev for ev in play.get("account_evidence") or []
             if isinstance(ev, dict) and (ev.get("quote") or ev.get("statement"))]
    if not shown:
        return None

    def source(ev):
        return _find(links, ev.get("quote")) if _page(ev) == _NEWS_PAGE else None

    ev = next((e for e in shown if source(e)), shown[0])
    url, publisher = source(ev) or ("", "")
    return {"quote": ev.get("quote") or "", "statement": ev.get("statement") or "",
            "kind": "Trigger" if ev.get("kind") == "trigger" else "Account evidence",
            "source_url": url, "source_label": publisher, "page": _page(ev)}


def _dead(db, links_by_account: dict) -> set:
    """The links among these the link check found do not open (one query)."""
    urls = sorted({u for links in links_by_account.values() for u, _ in links.values()})
    if not urls:
        return set()
    return {str(r["_id"]) for r in db[link_health.COLLECTION].find(
        {"_id": {"$in": urls}, "verdict": link_health.DEAD}, {"_id": 1})}


def _latest_signal(news: dict) -> dict | None:
    dated = [s for s in news.get("signals") or []
             if isinstance(s, dict) and s.get("headline") and (s.get("event_date") or s.get("publication_date"))]
    if not dated:
        return None
    s = max(dated, key=lambda s: str(s.get("event_date") or s.get("publication_date")))
    return {"headline": s["headline"], "date": str(s.get("event_date") or s.get("publication_date"))[:10]}


def rows(db, user: dict) -> list:
    from app.api.v1.accounts import urgency_of

    docs = my_accounts(db, user)
    ids = [str(d["_id"]) for d in docs]
    urgency = widget_store.committed_many(db, ids, "exec_urgency_score")
    plays = widget_store.committed_many(db, ids, "opportunity_narrative_plays")
    news = widget_store.committed_many(db, ids, "news_signals_feed")
    news_data = {str(d["_id"]): _data(news.get(str(d["_id"])), d["name"], "news_signals_feed",
                                      "recent_news_signals") for d in docs}
    links = {a: _news_links(n) for a, n in news_data.items()}
    dead = _dead(db, links)
    links = {a: {k: v for k, v in ls.items() if v[0] not in dead} for a, ls in links.items()}
    out = []
    for d in docs:
        a, name = str(d["_id"]), d["name"]
        u = urgency.get(a)
        score, max_score = urgency_of(u) if not account_overrides.is_hidden(
            name, "executive_dashboard") else (None, None)
        pdata = _data(plays.get(a), name, "opportunity_narrative_plays",
                      "solution_narrative_opportunity_map")
        listed = []
        for p in (pdata.get("opportunity_plays") or [])[:PLAYS_PER_ACCOUNT]:
            if not isinstance(p, dict) or not p.get("title"):
                continue
            ev = _evidence(p, links[a])
            if ev and ev["page"] and account_overrides.is_hidden(name, ev["page"]):
                ev["page"] = ""      # no link to a page this account does not show
            cat = str(p.get("category_label") or p.get("play_key") or "").upper()
            listed.append({"category": CATEGORY_LABELS.get(cat, cat.title()), "title": p["title"],
                           "priority": p.get("priority") or "",
                           "products": [x for x in p.get("hp_products") or [] if x],
                           "evidence": ev})
        m = _COUNTRY.search(name)
        out.append({
            "id": a, "name": name,
            "country": _COUNTRIES.get(m.group(1), m.group(1)) if m else "",
            "urgency_score": score, "urgency_max_score": max_score,
            "plays": listed,
            "latest_signal": _latest_signal(news_data[a]),
        })
    return out
