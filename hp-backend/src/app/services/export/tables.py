"""Dashboard widgets as tables for an Excel or CSV export.

One widget becomes one or more tables: its single values as one row, and each
list of records in it (signals, contacts, plays, topics) as a table of its
own, one row per record. Every row starts with the account's name, so the
tables of many accounts can be stacked.

The widget data is what the dashboard API returns. Fields that are workings
rather than content (fingerprints, ids, the checks a generator ran, rejected
candidates, HTML) are left out, and an urgency score the dashboard withholds
is replaced by the sentence the dashboard shows. New widgets export with no
code here: their fields are flattened the same way.

What the client agreed not to share is left out as well (27 Sep and 6 Oct):
no influence, priority, HP relevance or composite score, no priority flag and
not the data tool a contact came from. The contacts table is therefore an
allow-list - the columns of the Stakeholder Map's old CSV - with each
contact's talking points joined on, and the other stakeholder sections keep
only what the page shows.
"""

import re

NOT_SCORED = "Not scored due to insufficient data coverage (below 60%)"

# The pages a seller can export: the intelligence pages. Content Studio,
# Strategy Chat and Message Evaluator hold the seller's own drafts and chats.
EXPORTABLE_FEATURES = (
    "executive_dashboard", "recent_news_signals", "intent_demand_signals", "stakeholder_map",
    "solution_narrative_opportunity_map", "tech_landscape", "objection_playbook",
)

# Sheet names: Excel cuts a name at 31 characters, so each section has a short
# one. The full name stays in the Contents sheet. Keyed by the widget's name,
# because one widget (job postings) has a different name on two pages.
SHEET_NAMES = {
    "Executive Summary": "Executive Summary",
    "Financial & Workforce Key Metrics": "Key Metrics",
    "Job Postings (last 12 months)": "Job Postings 12m",
    "Urgency & Opportunity Score": "Urgency Score",
    "Strategic Priorities & Catalysts": "Strategic Priorities",
    "Live Event Signals Feed": "Live Signals",
    "Event Relevance & Sales Angles": "Event Relevance",
    "Prospect Contacts & Org Directory": "Contacts",
    "Buying Center & Influence Grouping": "Departments",
    "Per-Contact Opening Angle": "Opening Angles",
    "Opportunity Account Context": "Opportunity Context",
    "Opportunity Trigger Signals": "Trigger Signals",
    "HP Opportunity Plays & Impact": "Opportunity Plays",
    "Technographic Map": "Technographic Map",
    "Technology Stack Matrix": "Tech Stack",
    "Digital Technology Detections": "Tech Detections",
    "Web & Digital Infrastructure Stack": "Web Stack",
    "HP Product Recommendations": "HP Recommendations",
    "Incumbent Technology Context": "Incumbent Context",
    "Competitor Reframes & Proof Points": "Competitor Reframes",
    "Bombora Intent Research Topics": "Intent Topics",
    "HP Category & Theme Intent Summary": "Intent Themes",
    "Job Postings & Hybrid Roles": "Job Postings",
    "What They're Hiring For": "Hiring Families",
    "Tech Named in Job Ads": "Tech in Job Ads",
    "Hiring Signals for HP": "Hiring Signals",
}

# The contacts table: the Stakeholder Map's agreed CSV columns (the page's old
# "Export CSV", replaced by the header Export), then the talking points joined
# on by contact.
CONTACT_COLUMNS = (
    ("full_name", "Full name"), ("title", "Title"), ("normalized_department", "Department"),
    ("seniority_band", "Seniority"), ("email", "Email"), ("email_status", "Email status"),
    ("phone", "Phone"), ("phone_line_type", "Phone line type"), ("linkedin_url", "LinkedIn"),
)
TALKING_POINT_COLUMNS = (
    ("how_to_open", "How to open"), ("hp_play_focus", "HP play focus"),
    ("decision_power", "Decision power"),
)

# The other stakeholder sections, by allow-list: the page shows the contact
# count, the department split and the departments with their headcount. The
# rest - priority count and threshold, HP-relevance split, influence counts,
# score weights, the buying-committee coverage with each contact's source -
# is what the client agreed not to share or what the page does not show.
_ALLOWED = {
    "stakeholder_contacts_grid": {"total_contacts_count": None, "department_distribution": None},
    "stakeholder_influence_map": {"department_groups": ("department", "total_count"),
                                  "seniority_breakdown": None},
}
# Joined into the contacts table, so not a section of its own.
_JOINED = frozenset(("stakeholder_talking_points",))

# Per widget, fields left out at any depth: internal numbers the page does not
# show (the Opportunity Map's evidence-check count, recency weight, rule ids
# and rulebook version; the signal scoring config version), and the rulebook
# wording a service play carries - what HP says and how it must be put - which
# moved to Admin -> Rules at the client's request (refinements, 6 Oct).
_WIDGET_DROP = {
    "news_relevance_summary": frozenset(("scoring_config_version",)),
    "opportunity_narrative_plays": frozenset((
        "checks_met", "trigger_recency", "scale_fields_used", "rulebook_version",
        "intent_timing_gate", "rule_label", "system_action", "prohibitions",
        "indicative_only", "matched_terms")),
}

# The urgency widget's fields that hold a score the dashboard does not publish.
_WITHHELD = ("score", "withheld_score", "exact_score", "weighted_contributions")

# Workings, not content: left out at any depth.
_DROP_EXACT = frozenset((
    "html", "grounding_report", "confidence_report", "generation", "checks", "checked_fields",
    "allowed", "allowed_facts", "approved_facts", "hp_claim_rules", "dictionary_version",
    "assembled_by", "authored_by", "classifier", "candidates_returned", "entry_path",
    "deduped_from", "duplicates_removed", "facts_dropped_by_guardrail", "formula_authority",
    "prompt_version", "model", "trace", "debug", "raw", "id", "ids", "fallback_note",
    "corpus_cell_count", "enum_rejected", "descriptions_rejected", "below_brief",
    # the signal pipeline's own counters and flags
    "passed_gate_count", "deduped_count", "not_assessed_count", "cap", "relevance_assessed",
    "source_publisher_derived",
))
_DROP_PATTERN = re.compile(
    r"(^_|fingerprint|sha256|hash$|^gate_|rejected|rejection|^dropped|_ids?$|^debug|^raw_|"
    r"^withheld|matched_tokens|rule_condition|_conflict$|^normalized_)", re.I)
# Keys that are generated ids ("c-0afb93810cde", "claim_3685f5bfee5e", "0395776352a8").
_ID_KEY = re.compile(r"^(c-|claim_)?[0-9a-f]{12}(~\d+)?$")

MAX_CELL = 32_000          # Excel holds at most 32,767 characters in a cell
WIDE = 12                  # a group with more fields than this is a table, not columns
WIDE_IN_ROW = 8            # inside a record, a bigger group is written in one cell
_SCALARS = (str, int, float, bool)


def label(key: str) -> str:
    """'source_url' -> 'Source url'; 'hp_products' -> 'HP products'."""
    words = str(key).replace("_", " ").strip()
    words = re.sub(r"\bhp\b", "HP", words, flags=re.I)
    words = re.sub(r"\bceo\b", "CEO", words, flags=re.I)
    return words[:1].upper() + words[1:] if words else words


def _drop(key) -> bool:
    k = str(key)
    return k in _DROP_EXACT or bool(_DROP_PATTERN.search(k))


def withhold(widget_key: str, data):
    """An urgency score the dashboard withholds (coverage below 60%) is never
    exported: its fields go, and the dashboard's sentence takes its place."""
    if widget_key != "exec_urgency_score" or not isinstance(data, dict):
        return data
    if data.get("publishable") is False or data.get("available") is False:
        data = {k: v for k, v in data.items() if k not in _WITHHELD}
        return {"urgency_score": NOT_SCORED, **data}
    return data


def _cell(value) -> str | int | float | None:
    if value is None or (isinstance(value, (str, list, dict)) and not value):
        return None
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        return value[:MAX_CELL]
    if isinstance(value, list):
        if all(isinstance(v, _SCALARS) or v is None for v in value):
            return _cell("; ".join(str(_cell(v)) for v in value if _cell(v) is not None))
        return _cell(" | ".join(_inline(v) for v in value if _inline(v)))
    if isinstance(value, dict):
        return _cell(_inline(value))
    return _cell(str(value))


def _inline(value) -> str:
    """A record written inside one cell: 'Name: Jane Roe, Title: CIO'."""
    if isinstance(value, dict):
        parts = [f"{label(k)}: {_cell(v)}" for k, v in value.items()
                 if not _drop(k) and _cell(v) is not None]
        return ", ".join(parts)
    c = _cell(value)
    return "" if c is None else str(c)


def _flat(record: dict, prefix: str = "") -> dict:
    """One row from a record: nested fields as 'Parent > Child' columns."""
    row = {}
    for k, v in record.items():
        if _drop(k):
            continue
        name = f"{prefix}{label(k)}"
        if isinstance(v, dict) and v and not _is_keyed_records(v) and len(v) <= WIDE_IN_ROW:
            row.update(_flat(v, f"{name} > "))
        else:
            c = _cell(v)
            if c is not None:
                row[name] = c
    return row


def _is_records(value) -> bool:
    return isinstance(value, list) and bool(value) and all(isinstance(v, dict) for v in value)


def _is_keyed_records(value) -> bool:
    """A dict of records keyed by name or id ({"c-0afb93810cde": {...}})."""
    return (isinstance(value, dict) and len(value) > 1
            and all(isinstance(v, dict) for v in value.values()))


def _keyed_rows(value: dict) -> list:
    rows = []
    for k, v in value.items():
        row = {} if _ID_KEY.match(str(k)) else {"Name": str(k)}
        rows.append(row | _flat(v))
    return rows


def _collect(path: str, obj: dict, single: dict, lists: list) -> None:
    """Split a widget's data: single values into `single` ("Parent > Child"
    columns), record lists and big groups into `lists` as tables."""
    for k, v in obj.items():
        if _drop(k):
            continue
        name = f"{path}{label(k)}"
        if _is_records(v):
            lists.append((name, [_flat(r) for r in v]))
        elif _is_keyed_records(v) and len(v) > 3:
            lists.append((name, _keyed_rows(v)))
        elif isinstance(v, dict) and len(v) > WIDE:
            lists.append((name, [{"Name": str(k2), "Value": _cell(v2)} for k2, v2 in v.items()
                                 if not _drop(k2) and not _ID_KEY.match(str(k2))
                                 and _cell(v2) is not None]))
        elif isinstance(v, dict) and v:
            _collect(f"{name} > ", v, single, lists)
        else:
            c = _cell(v)
            if c is not None:
                single[name] = c


def _strip(value, keys: frozenset):
    if isinstance(value, dict):
        return {k: _strip(v, keys) for k, v in value.items() if k not in keys}
    if isinstance(value, list):
        return [_strip(v, keys) for v in value]
    return value


def _allowed(widget_key: str, data: dict) -> dict:
    """The widget's data with what may not be exported taken out."""
    allow = _ALLOWED.get(widget_key)
    if allow is None:
        return _strip(data, _WIDGET_DROP.get(widget_key, frozenset()))
    out = {}
    for k, fields in allow.items():
        if k not in data:
            continue
        v = data[k]
        if fields is not None and isinstance(v, list):
            v = [{f: r[f] for f in fields if f in r} for r in v if isinstance(r, dict)]
        out[k] = v
    return out


# Mirrors NO_INFO_TAG in hp-frontend components/stakeholder/ContactTags.tsx:
# a status that only says nothing could be found or checked shows no tag.
_NO_INFO_TAG = re.compile(
    r"^$|unknown|unavailable|not[\s_-]*(found|available|verified|provided|checked)"
    r"|could[\s_-]*not|can[\s_-]*not|cannot|unable|unverified|unverifiable|invalid"
    r"|pending|error|failed|^(n/?a|na|none|null|nil|-+)$", re.I)


def email_tag(email, status):
    """The email tag as the contact card shows it (emailTag in ContactTags.tsx)."""
    if not email:
        return None
    tag = "" if status is None else str(status).strip()
    if _NO_INFO_TAG.search(tag):
        return None
    return "CATCH_ALL" if tag.upper() == "CATCH_ALL" else tag


def phone_tag(phone, line_type):
    """The phone tag as the contact card shows it (phoneTag in ContactTags.tsx)."""
    if not phone:
        return None
    tag = "" if line_type is None else str(line_type).strip().upper()
    return None if _NO_INFO_TAG.search(tag) else tag


def _same_name(a, b) -> bool:
    def norm(v):
        return re.sub(r"\s+", " ", "" if v is None else str(v).lower()).strip()
    return norm(a) == norm(b)


def contact_rows(contacts, talking_points) -> list:
    """The contacts table: the allowed columns only, talking points joined on.

    A talking point is joined by contact_id; one whose stored name is someone
    else's (an id reused after a contacts reload) is not this contact's - the
    same check as the Stakeholder Map page."""
    talking_points = talking_points if isinstance(talking_points, dict) else {}
    rows = []
    for c in contacts or ():
        if not isinstance(c, dict):
            continue
        tp = talking_points.get(c.get("contact_id"))
        stored = tp.get("full_name") if isinstance(tp, dict) else None
        if not isinstance(tp, dict) or (isinstance(stored, str) and stored.strip()
                                        and not _same_name(stored, c.get("full_name"))):
            tp = {}
        row = {}
        for key, col in CONTACT_COLUMNS:
            if key == "email_status":
                v = email_tag(c.get("email"), c.get("email_status"))
            elif key == "phone_line_type":
                v = phone_tag(c.get("phone"), c.get("phone_line_type"))
            else:
                v = c.get(key)
            row[col] = _cell(v)
        for key, col in TALKING_POINT_COLUMNS:
            row[col] = _cell(tp.get(key))
        rows.append(row)
    return rows


def _short(name: str) -> str:
    return SHEET_NAMES.get(name, name)


def widget_tables(account_name: str, widget: dict) -> list:
    """[(sheet title, section title, rows)] for one widget of one account; []
    when it is empty. The sheet title is short (Excel allows 31 characters);
    the section title is the dashboard's full name.

    Rows are dicts of column -> value, each starting with "Account"."""
    data = widget.get("data")
    if widget.get("status") == "empty" or not isinstance(data, dict) or not data:
        return []
    key = widget.get("widget_key", "")
    data = _allowed(key, withhold(key, data))
    name = widget.get("widget_name") or label(key or "Section")
    single, lists = {}, []
    _collect("", data, single, lists)
    out = []
    if single:
        # Beside its lists, the single values are the section's summary.
        sheet = f"{_short(name)} Summary" if lists else _short(name)
        out.append((sheet if len(sheet) <= 31 else _short(name), name, [single]))
    for list_name, rows in lists:
        rows = [r for r in rows if r]
        if not rows:
            continue
        if not single and len(lists) == 1:
            out.append((_short(name), name, rows))
        else:
            sheet = f"{_short(name)} - {list_name}"
            # Too long for a sheet name: the list's own name ("Service plays").
            out.append((sheet if len(sheet) <= 31 else list_name[:31], f"{name} - {list_name}",
                        rows))
    return [(sheet, section, [{"Account": account_name, **r} for r in rows])
            for sheet, section, rows in out]


def page_tables(account_name: str, widgets: list) -> list:
    """[(sheet title, section title, rows)] for one page of one account.

    The Stakeholder Map's contacts are one table of the agreed columns with
    the talking points joined on; every other widget is widget_tables."""
    widgets = [w for w in widgets if isinstance(w, dict)]
    by_key = {w.get("widget_key"): w for w in widgets}
    out = []
    for w in widgets:
        key = w.get("widget_key")
        if key in _JOINED:
            continue
        if key != "stakeholder_contacts_grid":
            out += widget_tables(account_name, w)
            continue
        data = w.get("data")
        if w.get("status") == "empty" or not isinstance(data, dict) or not data:
            continue
        tp_data = (by_key.get("stakeholder_talking_points") or {}).get("data")
        tps = tp_data.get("talking_points") if isinstance(tp_data, dict) else None
        name = w.get("widget_name") or "Contacts"
        rows = contact_rows(data.get("contacts"), tps)
        if rows:
            out.append((_short(name), f"{name} - Contacts",
                        [{"Account": account_name, **r} for r in rows]))
        # The summary (contact count, department split) on a sheet of its own.
        out += [(f"{sheet} Summary" if sheet == _short(name) else sheet, section, rows)
                for sheet, section, rows in widget_tables(account_name, w)]
    return out
