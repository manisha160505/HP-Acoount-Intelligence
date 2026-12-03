"""Grounding enforcement shared by every inferred extractor.

The prompts already forbid invention. This module makes that a checked property
rather than an instruction: it rebuilds the account's own uploaded data as a
corpus, and rejects generated text carrying a number, URL or product name that
does not appear in it.

Nothing here is specific to any account - the corpus is whatever that account
uploaded, read at runtime.
"""

import logging
import re

logger = logging.getLogger(__name__)

# A number needs at least two digits to be worth checking: single digits show up
# in ordinary phrasing ("1-2 sentences", "a 3-year cycle") rather than as claims.
_NUMBER_RE = re.compile(r"\d[\d,\.]*")
# A percentage is a strong quantitative claim, so it must be quoted rather than
# assembled: "47%" passes only if "47%" itself appears in the data, not merely
# because the token 47 turns up somewhere as an id or a score.
_PERCENT_RE = re.compile(r"(\d[\d,\.]*)\s*%")
_URL_RE = re.compile(r"https?://[^\s\"'<>)\]]+", re.I)

# The HP lines a generated record may name. Same list the Live Signals scorer
# already enum-checks hp_play against.
HP_PRODUCT_LINES = [
    "Z by HP Workstations",
    "HP Elite / Pro PCs",
    "HP EliteBook",
    "HP ProBook",
    "HP Wolf Security",
    "Poly Collaboration",
    "Poly Studio",
    # Confirmed by HP, 1 Oct: Poly Lens and HP Poly Room Compute are sellable
    # lines in their own right, not features inside Poly Studio. Spec 2.3
    # offers all four to the AV & Collaboration Systems Manager.
    "Poly Lens",
    "HP Poly Room Compute",
    "HP Enterprise Print / MPS",
    "HP Enterprise Printing & MPS",
    # 3D. The line existed everywhere except here: the opportunity map has a
    # "3d" play key, a 3D resource URL and a 3D display name, and 63 of the 90
    # case studies are 3D - but with no member on this list a 3D play could
    # never carry a correct product. "HP 3D Printing Solutions" fell through
    # the "print" token below and was tagged HP Enterprise Print / MPS on every
    # account, which is why the client saw a Managed Print Services case study
    # on a 3D printing card on 27 Sep. Named as PLAY_DISPLAY_NAMES names it.
    "HP Multi Jet Fusion (3D)",
    "HP Anyware / DaaS",
    "HP Anyware",
    "HP DaaS",
    # The rulebook's service families. Added so a rule that matches an
    # account's technology can actually name the card it belongs to - without
    # these, WXP 08 matched Google Workspace and had nowhere to put the answer.
    "HP Workforce Experience Platform",
    "HP Care Pack Services",
    "HP Lifecycle & Sustainability Services",
    "HP Deployment & Configuration Services",
    "HP IQ for Enterprise",
    # The revision's tenth family. Named as HP names it in the document's own
    # section heading, "Original HP Ink portfolio rules", so the line a card
    # shows is the client's wording rather than ours.
    "Original HP Ink",
]


def _norm(text) -> str:
    return " ".join(str(text or "").split()).lower()


def _digits(text) -> str:
    return re.sub(r"[,\s]", "", _norm(text))


class Corpus:
    """Every cell of an account's uploaded data, in forms cheap to check against."""

    def __init__(self, cells: list[str]):
        self.cells = [c for c in cells if c]
        self.blob = " || ".join(_norm(c) for c in self.cells)
        # The set of number TOKENS the data actually contains. An earlier version
        # concatenated every digit into one blob and asked whether a number was a
        # substring of it - across a few hundred cells that matches almost any
        # short number by accident (inside a phone number, an id, a date), so the
        # check passed things it should have caught.
        self.numbers = set()
        for c in self.cells:
            for raw in _NUMBER_RE.findall(str(c)):
                tok = _digits(raw).rstrip(".")
                if tok:
                    self.numbers.add(tok)
                    # A figure written "36" should also match a cell holding
                    # "36.0", and vice versa.
                    if "." in tok:
                        whole = tok.split(".")[0]
                        if whole:
                            self.numbers.add(whole)
        self.percents = {_digits(m).rstrip(".")
                         for c in self.cells for m in _PERCENT_RE.findall(str(c))}
        self.urls = {_norm(u) for c in self.cells for u in _URL_RE.findall(str(c))}

    @property
    def cell_count(self) -> int:
        return len(self.cells)

    def contains(self, quote: str) -> bool:
        """True when the text appears verbatim somewhere in the uploaded data."""
        n = _norm(quote)
        return bool(n) and n in self.blob

    def unsourced_numbers(self, text: str) -> list[str]:
        """Numbers in the text that do not appear anywhere in the uploads."""
        out = []
        text = str(text or "")

        # Percentages first, and strictly.
        for raw in set(_PERCENT_RE.findall(text)):
            d = _digits(raw).rstrip(".")
            if d and d not in self.percents:
                out.append(raw + "%")
        pct_tokens = {_digits(r).rstrip(".") for r in _PERCENT_RE.findall(text)}

        for raw in set(_NUMBER_RE.findall(text)):
            d = _digits(raw).rstrip(".")
            if len(d) < 2:
                continue
            if d in pct_tokens:
                continue          # already judged by the percentage rule above
            # Exact token membership, not substring containment.
            if d in self.numbers:
                continue
            if "." in d and d.split(".")[0] in self.numbers:
                continue
            out.append(raw)
        return sorted(out)

    def unsourced_urls(self, text: str) -> list[str]:
        """URLs in the text that were not supplied by the account's own data."""
        return sorted({u for u in _URL_RE.findall(str(text or ""))
                       if _norm(u).rstrip("/") not in {x.rstrip("/") for x in self.urls}})


def corpus_from_texts(texts) -> Corpus:
    """A Corpus over an arbitrary list of strings.

    Used for the HP product-fact corpus, which is built from the approved,
    guardrail-filtered claims for one recommendation rather than from an
    account's uploads. It is deliberately kept separate from the account
    corpus: a figure that exists only in HP marketing may never be used to
    describe the account, and account data may never be used to justify an HP
    product claim. That separation is guardrail 13 - "HP decks cannot create
    account evidence".
    """
    return Corpus([str(t) for t in (texts or []) if str(t or "").strip()])


def build_corpus(records_by_dataset: dict[str, list[dict]]) -> Corpus:
    """Build a Corpus from already-read dataset records.

    Callers pass what they have already loaded through their own
    `_read_dataset_records`, so this adds no second file-reading path.
    """
    cells: list[str] = []
    # google_news rows written by the monthly refresh carry its own labels and
    # a model-written summary: only what the article said may ground a claim,
    # in every feature (Live Signals review, 4 Dec 2026).
    from app.services.extractors.datasets import source_fields_only
    records_by_dataset = {k: ([source_fields_only(k, r) for r in rows or []] if k == "google_news" else rows)
                          for k, rows in (records_by_dataset or {}).items()}
    for rows in records_by_dataset.values():
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            for value in row.values():
                if value is None:
                    continue
                s = str(value).strip()
                if s:
                    cells.append(s)
    return Corpus(cells)


# Token -> canonical HP line. A generated product name is accepted when it names
# a real HP line, whatever SKU wording the model used ("HP Z Workstations",
# "Poly Voyager Headsets"); anything naming no HP line at all is rejected.
HP_LINE_TOKENS = [
    # The rulebook's service families first: they are the most specific, and a
    # bare "print" or "poly" further down would otherwise claim a scan or a
    # collaboration-monitoring offering before these are reached.
    (("workforce experience", "wxp", "dex roi"), "HP Workforce Experience Platform"),
    (("care pack", "next business day", "accidental damage protection",
      "advanced exchange", "defective media retention", "travel support"),
     "HP Care Pack Services"),
    # "lifecycle & sustainability" rather than a bare "lifecycle": rule 2's own
    # fact reads "SIPP / long lifecycle / global SKU positioning", and a loose
    # token would route an EliteBook claim to the services corpus.
    (("lifecycle & sustainability", "device life extension",
      "carbon emissions sync", "preventive maintenance"),
     "HP Lifecycle & Sustainability Services"),
    (("deployment & configuration", "imaging service",
      "device registration service", "bios settings service",
      "application and package installation",
      "operating system version control"),
     "HP Deployment & Configuration Services"),
    (("hp iq", "ask iq", "iq for enterprise"), "HP IQ for Enterprise"),
    # Never a bare "ink": the print rules are full of "ink" as an ordinary
    # noun, and a loose token would pull a managed-print claim into the
    # supplies line.
    (("original hp ink", "instant ink", "ink portfolio", "ink cartridge"),
     "Original HP Ink"),
    (("z by hp", "hp z", "workstation"), "Z by HP Workstations"),
    # "hp elite" and "hp pro" match the way the line is actually written. The
    # list previously held only the SKU-shaped spellings ("elitebook", "elite
    # pc") and the two separator forms ("elite /", "elite and pro"), so "HP
    # Elite", "HP Elite & Pro PCs" and "HP Elite/Pro PCs" all resolved to no HP
    # line - including the last two, which this codebase's own prompts instruct
    # the model to produce (see recent_news_signals and objection_playbook).
    #
    # In the evaluator that was a grounding leak rather than a cosmetic miss: a
    # claim naming no HP line routes to the ACCOUNT corpus, so "HP Elite
    # protects 240 device models" could be verified against a row that happened
    # to contain 240 for an unrelated reason. Guardrail 13 exists to stop an HP
    # capability claim being answered by account data.
    #
    # Both tokens are prefixed with "hp " on purpose. A bare "elite" or "pro"
    # appears in ordinary prose ("elite performance", "pro tier") and in other
    # vendors' names, and would route that text to the HP corpus.
    (("elitebook", "probook", "hp elite", "hp pro", "elite pc", "pro pc",
      "elite /", "elite and pro"),
     "HP Elite / Pro PCs"),
    (("wolf",), "HP Wolf Security"),
    # The Poly lines, most specific first. The bare ("poly",) rule below is a
    # catch-all and would otherwise claim all four: before these existed, a
    # model returning "Poly Studio" was stored as "Poly Collaboration", so the
    # distinction spec 2.3 draws between them never survived the way in.
    (("poly lens",), "Poly Lens"),
    (("poly room compute", "room compute", "poly room"), "HP Poly Room Compute"),
    (("poly studio",), "Poly Studio"),
    (("poly",), "Poly Collaboration"),
    # 3D BEFORE print, and the order is load-bearing: every 3D name contains
    # the word "print". Same reason "ink" is spelled out above rather than left
    # bare - a loose token pulls a claim into the wrong line.
    (("multi jet fusion", "jet fusion", "metal jet", "3d print", "3d printing",
      "additive manufacturing"),
     "HP Multi Jet Fusion (3D)"),
    (("print", "mps"), "HP Enterprise Print / MPS"),
    (("anyware", "daas", "device as a service"), "HP Anyware / DaaS"),
]


def normalize_hp_product(name) -> str | None:
    """Canonical HP line for a generated product name, or None when it names no
    HP line. Rejects a competitor's product outright."""
    n = _norm(name)
    if not n:
        return None
    for tokens, canonical in HP_LINE_TOKENS:
        if any(t in n for t in tokens):
            return canonical
    return None


def assert_enum(value, allowed: list[str]):
    """Return the value only when it is one of `allowed`, else None."""
    v = str(value or "").strip()
    if not v:
        return None
    lookup = {a.lower(): a for a in allowed}
    return lookup.get(v.lower())


def filter_enum_list(values, allowed: list[str]) -> tuple[list[str], list[str]]:
    """Split a model-supplied list into (kept, rejected) against an allow-list.

    Anything that is not a list - a bare string, a number - is rejected whole
    rather than iterated: a number would raise and fail the caller's whole
    feature, and a string would be read one character at a time.
    """
    kept, rejected = [], []
    if values is None or values == "":
        return kept, rejected
    if not isinstance(values, (list, tuple)):
        return kept, [str(values)]
    for v in values:
        # Products resolve by HP line; other enums stay exact.
        hit = normalize_hp_product(v) if allowed is HP_PRODUCT_LINES else assert_enum(v, allowed)
        if hit:
            if hit not in kept:
                kept.append(hit)
        else:
            rejected.append(str(v))
    return kept, rejected


class GroundingReport:
    """Running tally, stored on the widget so the guarantee is inspectable."""

    def __init__(self, corpus: Corpus, checked_fields: list[str]):
        self.corpus_cell_count = corpus.cell_count
        self.checked_fields = list(checked_fields)
        self.numbers_checked = 0
        self.numbers_rejected: list[str] = []
        self.urls_checked = 0
        self.urls_rejected: list[str] = []
        self.enum_rejected: list[str] = []

    def as_dict(self) -> dict:
        return {
            "corpus_cell_count": self.corpus_cell_count,
            "checked_fields": self.checked_fields,
            "numbers_checked": self.numbers_checked,
            "numbers_rejected": self.numbers_rejected,
            "urls_checked": self.urls_checked,
            "urls_rejected": self.urls_rejected,
            "enum_rejected": self.enum_rejected,
        }


def check_text(corpus: Corpus, report: GroundingReport, label: str,
               *texts: str) -> tuple[list[str], list[str]]:
    """Check every supplied string. Returns (bad_numbers, bad_urls) and records
    the outcome on the report."""
    bad_numbers, bad_urls = [], []
    for text in texts:
        if not text:
            continue
        report.numbers_checked += len(set(_NUMBER_RE.findall(str(text))))
        report.urls_checked += len(_URL_RE.findall(str(text)))
        bad_numbers.extend(corpus.unsourced_numbers(text))
        bad_urls.extend(corpus.unsourced_urls(text))
    if bad_numbers:
        report.numbers_rejected.extend(f"{label}: {n}" for n in bad_numbers)
        logger.warning("grounding: %s carries unsourced number(s) %s", label, bad_numbers)
    if bad_urls:
        report.urls_rejected.extend(f"{label}: {u}" for u in bad_urls)
        logger.warning("grounding: %s carries unsourced URL(s) %s", label, bad_urls)
    return sorted(set(bad_numbers)), sorted(set(bad_urls))


def strip_unsourced_urls(corpus: Corpus, text: str) -> str:
    """Remove any URL the uploads do not contain, leaving the rest of the text."""
    if not text:
        return text
    out = str(text)
    for u in corpus.unsourced_urls(out):
        out = out.replace(u, "").strip()
    return re.sub(r"\s{2,}", " ", out).strip()
