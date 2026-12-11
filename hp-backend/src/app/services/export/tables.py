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
"""

import re

NOT_SCORED = "Not scored due to insufficient data coverage (below 60%)"

# The pages a seller can export: the intelligence pages. Content Studio,
# Strategy Chat and Message Evaluator hold the seller's own drafts and chats.
EXPORTABLE_FEATURES = (
    "executive_dashboard", "recent_news_signals", "intent_demand_signals", "stakeholder_map",
    "solution_narrative_opportunity_map", "tech_landscape", "objection_playbook",
)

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


def widget_tables(account_name: str, widget: dict) -> list:
    """[(table title, rows)] for one widget of one account; [] when it is empty.

    Rows are dicts of column -> value, each starting with "Account"."""
    data = widget.get("data")
    if widget.get("status") == "empty" or not isinstance(data, dict) or not data:
        return []
    data = withhold(widget.get("widget_key", ""), data)
    name = widget.get("widget_name") or label(widget.get("widget_key", "Section"))
    single, lists = {}, []
    _collect("", data, single, lists)
    out = []
    if single:
        out.append((name, [single]))
    for list_name, rows in lists:
        rows = [r for r in rows if r]
        if rows:
            title = name if not single and len(lists) == 1 else f"{name} - {list_name}"
            out.append((title, rows))
    return [(title, [{"Account": account_name, **r} for r in rows]) for title, rows in out]
