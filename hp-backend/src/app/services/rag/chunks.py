"""An account's dashboard, cut into searchable chunks for the multi-account chat.

Each chunk is one self-contained piece of a widget: one person, one news signal,
one play, one objection card, a block of intent topics, or a widget's overview.
A chunk read on its own still says which account and section it belongs to:
its text starts with "Account: ... | Section: ... | Item: ...".

The widget data is first cleaned with `strategy.context.compact`, the same
cleaning the single-account chat uses, so search sees exactly what the chat
sees. Pure functions: no database, no network.
"""

import hashlib
import json

# Bookkeeping that carries no fact about the account: versions, fingerprints,
# how a widget was generated and checked.
DROP_KEYS = frozenset({
    "grounding_report", "generation", "evidence_fingerprint", "contacts_fingerprint",
    "signals_fingerprint", "fingerprint", "knowledge_version", "prompt_version",
    "rulebook_version", "scoring_config_version", "assembled_by", "evidence_ids",
    # news rows the gate rejected (too old, no link): not news about the account
    "gate_rejections",
})

# What the client agreed not to show (27 Sep, 6 Oct): a contact's influence,
# priority, HP relevance and composite score, the score weights, the priority
# flag and the source tool. The chat can only quote what is indexed, so these
# never reach the index. The same rules as the header Export
# (services/export/tables.py, PR #124): share one copy once both are merged.
CONTACT_FIELDS = ("contact_id", "name", "full_name", "title", "department", "normalized_department",
                  "seniority_band", "email", "email_status", "phone", "phone_line_type",
                  "linkedin_url")
TALKING_POINT_FIELDS = ("contact_id", "full_name", "how_to_open", "hp_play_focus",
                        "decision_power", "pain_points")
# Per widget, the fields kept: a list of keys keeps those keys of each record.
_ALLOWED = {
    "stakeholder_contacts_grid": {"total_contacts_count": None, "department_distribution": None,
                                  "contacts": CONTACT_FIELDS},
    "stakeholder_influence_map": {"department_groups": ("department", "total_count"),
                                  "seniority_breakdown": None},
}
# Per widget, fields left out at any depth. The Opportunity Map's entry path
# names each play's target contacts by influence, and the page does not show it.
_WIDGET_DROP = {
    "opportunity_narrative_plays": frozenset((
        "entry_path", "checks_met", "trigger_recency", "scale_fields_used", "rulebook_version",
        "intent_timing_gate", "rule_label", "system_action", "prohibitions",
        "indicative_only", "matched_terms")),
}


def _strip(value, keys: frozenset):
    if isinstance(value, dict):
        return {k: _strip(v, keys) for k, v in value.items() if k not in keys}
    if isinstance(value, list):
        return [_strip(v, keys) for v in value]
    return value


def shareable(widget_key: str, data):
    """The widget's data without what the client agreed not to show."""
    if not isinstance(data, dict):
        return data
    if widget_key == "stakeholder_talking_points":
        tps = data.get("talking_points")
        if isinstance(tps, dict):
            tps = {k: {f: v[f] for f in TALKING_POINT_FIELDS if f in v} if isinstance(v, dict) else v
                   for k, v in tps.items()}
        return {"talking_points": tps} if tps is not None else {}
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


# The field that names a record, in order of preference.
TITLE_KEYS = ("name", "full_name", "headline", "title", "play_name", "objection",
              "category", "theme", "label", "topic", "technology", "tag", "family",
              "role", "driver")

# Size limits, in characters (about 4 per token).
MAX_CHARS = 4000     # a chunk above this is split
GROUP_CHARS = 1500   # small records are grouped up to this size
TABLE_ROWS = 40      # rows of a wide table per chunk


def _clean(value):
    if isinstance(value, dict):
        return {k: _clean(v) for k, v in value.items() if k not in DROP_KEYS}
    if isinstance(value, list):
        return [_clean(v) for v in value]
    return value


def _scalar(v) -> str:
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return str(v)


def render(value, indent: int = 0) -> list:
    """Readable "key: value" lines; lists of plain values on one line."""
    pad = "  " * indent
    lines = []
    if isinstance(value, dict):
        for k, v in value.items():
            if isinstance(v, (dict, list)) and v and not _plain_list(v):
                lines.append(f"{pad}{k}:")
                lines.extend(render(v, indent + 1))
            else:
                lines.append(f"{pad}{k}: {_inline(v)}")
    elif isinstance(value, list):
        for item in value:
            if isinstance(item, (dict, list)) and not _plain_list(item):
                lines.append(f"{pad}-")
                lines.extend(render(item, indent + 1))
            else:
                lines.append(f"{pad}- {_inline(item)}")
    else:
        lines.append(pad + _scalar(value))
    return lines


def _plain_list(v) -> bool:
    return isinstance(v, list) and all(not isinstance(x, (dict, list)) for x in v)


def _inline(v) -> str:
    if isinstance(v, list):
        return ", ".join(_scalar(x) for x in v)
    if isinstance(v, dict):
        return json.dumps(v, ensure_ascii=False, default=str)
    return _scalar(v)


def title_of(record: dict, fallback: str = "") -> str:
    for k in TITLE_KEYS:
        v = record.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()[:120]
    return fallback


def _records(data: dict) -> tuple:
    """(overview fields, [(field, key, record)]): a widget's list-of-dict and
    id-keyed fields become records; the rest stays in the overview."""
    overview, records = {}, []
    for field, v in data.items():
        if isinstance(v, list) and v and all(isinstance(x, dict) for x in v):
            # The list's order is the dashboard's ranking (plays, priorities,
            # signals): each record keeps its place, so "the top play" can be
            # answered from a single chunk.
            records.extend((field, str(i), {"position": f"{i + 1} of {len(v)} in {field}", **x})
                           for i, x in enumerate(v))
        elif (isinstance(v, dict) and len(v) >= 3
              and all(isinstance(x, dict) for x in v.values())):
            records.extend((field, str(k), x) for k, x in v.items())
        elif _big(v):
            # A long list or map of plain values (the tech stack, technology ->
            # source): its own piece, named after the field.
            records.append((field, "", {field: v}))
        else:
            overview[field] = v
    return overview, records


def _big(v) -> bool:
    if isinstance(v, dict):
        return len(v) > 20 and all(not isinstance(x, (dict, list)) for x in v.values())
    return isinstance(v, list) and len(v) > 20 and _plain_list(v)


def _table_chunks(data: dict) -> tuple:
    """The intent topics table: header once, rows in blocks."""
    cols, rows = data.get("topics_columns"), data.get("topics_rows")
    if not (isinstance(cols, list) and isinstance(rows, list)):
        return data, []
    rest = {k: v for k, v in data.items() if k not in ("topics_columns", "topics_rows")}
    blocks = []
    for start in range(0, len(rows), TABLE_ROWS):
        part = rows[start:start + TABLE_ROWS]
        text = [" | ".join(map(str, cols))]
        text += [" | ".join("" if c is None else _inline(c) for c in r) for r in part]
        blocks.append((f"topics {start + 1}-{start + len(part)}", text))
    return rest, blocks


def _split(lines: list, limit: int = MAX_CHARS) -> list:
    parts, cur, size = [], [], 0
    for line in lines:
        if line and len(line) > limit:   # one huge line: cut it
            line = line[:limit]
        if cur and size + len(line) + 1 > limit:
            parts.append(cur)
            cur, size = [], 0
        cur.append(line)
        size += len(line) + 1
    if cur:
        parts.append(cur)
    return parts


def _id(*parts) -> str:
    return "c" + hashlib.sha1("|".join(map(str, parts)).encode()).hexdigest()[:20]


# A score the dashboard does not publish (coverage under the minimum) must not
# reach the chat either: these fields carry it, or add up to it.
WITHHELD_KEYS = ("score", "withheld_score", "exact_score", "weighted_contributions")
FORMULA_KEYS = ("formula", "formula_authority")


def _withhold(widget_key: str, data):
    if widget_key != "exec_urgency_score" or not isinstance(data, dict):
        return data
    if data.get("publishable") is False or data.get("available") is False:
        # The formula and driver weights go too: with them the withheld score
        # can be worked out again from the driver values (the model did).
        data = {k: v for k, v in data.items() if k not in WITHHELD_KEYS + FORMULA_KEYS}
        if isinstance(data.get("drivers"), list):
            data["drivers"] = [_unweighted(d) for d in data["drivers"]]
        data = {"urgency_score": NOT_SCORED, **data}
    return data


def _unweighted(driver):
    if not isinstance(driver, dict):
        return driver
    d = {k: v for k, v in driver.items() if k != "weight"}
    if isinstance(d.get("rationale_lines"), list):
        d["rationale_lines"] = [x for x in d["rationale_lines"]
                                if not str(x).startswith("Weight ")]
    return d


def widget_chunks(account: dict, feature_key: str, widget: dict, names: dict | None = None) -> list:
    """Chunks for one widget. `widget` is as the dashboard API returns it;
    `names` maps record ids (contacts, signals) to a readable title, so a
    talking point keyed by contact id says whose it is."""
    from app.services.strategy.context import compact

    names = names or {}
    wkey = widget["widget_key"]
    if widget.get("status") not in ("available", "partial") or not widget.get("data"):
        return []
    data = _withhold(wkey, _clean(compact(wkey, shareable(wkey, widget["data"]))))
    section = f"{widget.get('widget_name') or wkey} ({feature_key})"
    head = f"Account: {account['name']} | Section: {section}"
    pieces = []   # (item key, item title, lines)

    data, table = _table_chunks(data)
    overview, records = _records(data)
    if overview:
        pieces.append(("overview", "overview", render(overview)))
    small = []
    for field, key, rec in records:
        title = title_of(rec) or names.get(key) or (f"{field} {key}" if key else field.replace("_", " "))
        lines = render(rec)
        if sum(len(x) + 1 for x in lines) < GROUP_CHARS // 3:
            small.append((f"{field}:{key}", title, lines))
        else:
            pieces.append((f"{field}:{key}", title, lines))
    # Group the small records so each chunk carries some substance.
    group, gsize = [], 0
    for item in [*small, None]:
        size = 0 if item is None else sum(len(x) + 1 for x in item[2])
        if group and (item is None or gsize + size > GROUP_CHARS):
            lines = []
            for _, t, ls in group:
                lines += [f"[{t}]", *ls]
            pieces.append((group[0][0] + "+", ", ".join(t for _, t, _ in group)[:120], lines))
            group, gsize = [], 0
        if item is not None:
            group.append(item)
            gsize += size
    for key, lines in table:
        pieces.append((key, key, lines))

    out = []
    for key, title, lines in pieces:
        parts = _split(lines)
        for n, part in enumerate(parts):
            item = title + (f" (part {n + 1}/{len(parts)})" if len(parts) > 1 else "")
            text = f"{head} | Item: {item}\n" + "\n".join(part)
            out.append({
                "chunk_id": _id(account["id"], wkey, key, n),
                "account_id": account["id"],
                "account_name": account["name"],
                "feature_key": feature_key,
                "widget_key": wkey,
                "section": section,
                "item": item,
                "text": text,
                "content_hash": hashlib.sha1(text.encode()).hexdigest(),
                "source_updated_at": widget.get("updated_at") or "",
            })
    return out


def id_names(features: dict) -> dict:
    """Record id -> title across an account's widgets (contacts, signals)."""
    names = {}
    for widgets in features.values():
        for w in widgets if isinstance(widgets, list) else []:
            for v in (w.get("data") or {}).values():
                if isinstance(v, list):
                    for rec in v:
                        if isinstance(rec, dict):
                            t = title_of(rec)
                            for k in ("id", "contact_id", "signal_id", "key"):
                                if t and rec.get(k):
                                    names[str(rec[k])] = t
    return names


def _join_duplicates(features: dict) -> dict:
    """Two widgets that repeat the news feed, folded so each fact is indexed
    once: the opportunity triggers (the same rows as the feed, as the chat's
    `_dedupe_triggers` notes) and the relevance scores (one entry per signal
    id, joined onto that signal's own chunk)."""
    by_key = {w.get("widget_key"): w for ws in features.values() if isinstance(ws, list) for w in ws}
    feed = by_key.get("news_signals_feed")
    signals = ((feed or {}).get("data") or {}).get("signals")
    if not isinstance(signals, list):
        return features
    scores = ((by_key.get("news_relevance_summary") or {}).get("data") or {}).get("scores") or {}
    joined = []
    for s in signals:
        extra = scores.get(str(s.get("signal_id"))) if isinstance(s, dict) else None
        if isinstance(extra, dict):
            s = {**s, "relevance_scoring": {k: v for k, v in extra.items()
                                            if k not in ("signal_id", "gate_pass", "gate_reject_reason")}}
        joined.append(s)
    out = {}
    for fk, ws in features.items():
        if not isinstance(ws, list):
            out[fk] = ws
            continue
        new = []
        for w in ws:
            key, data = w.get("widget_key"), w.get("data") or {}
            if key == "news_signals_feed":
                w = {**w, "data": {**data, "signals": joined}}
            elif key == "news_relevance_summary" and scores:
                w = {**w, "data": {**{k: v for k, v in data.items() if k != "scores"},
                                   "scores_note": "each signal's scores are on its Live Signals chunk"}}
            elif key == "opportunity_trigger_signals" and data.get("triggers") == signals:
                w = {**w, "data": {**{k: v for k, v in data.items() if k != "triggers"},
                                   "triggers_note": "the same %d signals as the Live Signals feed" % len(signals)}}
            new.append(w)
        out[fk] = new
    return out


NOT_SCORED = "Not scored due to insufficient data coverage (below 60%)."


def _w(features: dict, key: str) -> dict:
    for ws in features.values():
        for w in ws if isinstance(ws, list) else []:
            if w.get("widget_key") == key and w.get("status") in ("available", "partial"):
                return w.get("data") or {}
    return {}


def digest_chunk(account: dict, features: dict) -> dict | None:
    """One overview chunk per account, built from its widgets without a model:
    the rankings and headline figures that questions like "top play", "most
    urgent" or "compare my accounts" need, which single items cannot carry
    (search returns items by topic, not by rank)."""
    lines = [f"Account: {account['name']} | Section: Account Overview (all sections, in dashboard order)"]
    summary = _w(features, "exec_summary_card")
    for k in ("industry_classification", "hq_location", "domain"):
        if summary.get(k):
            lines.append(f"{k.replace('_', ' ')}: {summary[k]}")
    metrics = _w(features, "exec_key_metrics")
    for k in ("employee_count", "revenue"):
        if metrics.get(k):
            lines.append(f"{k.replace('_', ' ')}: {metrics[k]}")
    ceo = metrics.get("ceo") or {}
    if ceo.get("name"):
        lines.append(f"CEO: {ceo['name']} ({ceo.get('title', '')})")
    urgency = _w(features, "exec_urgency_score")
    if urgency:
        if urgency.get("publishable") and urgency.get("score") is not None:
            lines.append(f"urgency score: {urgency['score']} / {urgency.get('max_score', 100)} "
                         f"(coverage {urgency.get('coverage_percent')}%)")
        else:
            lines.append("urgency score: " + NOT_SCORED)
        for d in urgency.get("drivers") or []:
            if isinstance(d, dict) and d.get("label"):
                lines.append(f"  urgency driver: {d['label']} = {d.get('value')}")
    pri = _w(features, "exec_strategic_priorities")
    sentences = (pri.get("executive_summary") or {}).get("sentences") or []
    if sentences:
        lines.append("executive summary: " + " ".join(sentences))
    for i, p in enumerate(pri.get("priorities") or [], 1):
        if isinstance(p, dict) and p.get("title"):
            lines.append(f"strategic priority #{i}: {p['title']}")
    plays = _w(features, "opportunity_narrative_plays")
    for i, p in enumerate(plays.get("opportunity_plays") or [], 1):
        if isinstance(p, dict) and p.get("title"):
            prods = ", ".join(p.get("hp_products") or []) if isinstance(p.get("hp_products"), list) else p.get("hp_products") or ""
            lines.append(f"HP opportunity play #{i}: {p['title']} (priority {p.get('priority', '')}"
                         + (f"; HP products: {prods}" if prods else "") + ")")
    for i, p in enumerate(plays.get("service_plays") or [], 1):
        if isinstance(p, dict) and p.get("title"):
            lines.append(f"HP service play #{i}: {p['title']}")
    recs = _w(features, "technographic_hp_recommendations")
    for i, r in enumerate(recs.get("recommendations") or [], 1):
        if isinstance(r, dict) and (r.get("hp_family") or r.get("category_name")):
            lines.append(f"HP product recommendation #{i}: {r.get('hp_family') or ''} for {r.get('category_name') or ''}")
    intent = _w(features, "intent_category_summary")
    cats = [c for c in intent.get("hp_categories") or [] if isinstance(c, dict)]
    cats.sort(key=lambda c: -((c.get("primary") or {}).get("score") or 0))
    for c in cats:
        prim = c.get("primary") or {}
        if prim.get("score") is not None:
            lines.append(f"HP category intent: {c.get('category')} = {prim['score']}/100 "
                         f"({prim.get('stage', '')}, trend {prim.get('trend_label', '')})")
    feed = _w(features, "news_signals_feed")
    signals = [s for s in feed.get("signals") or [] if isinstance(s, dict)]
    signals.sort(key=lambda s: str(s.get("event_date") or ""), reverse=True)
    for s in signals[:8]:
        lines.append(f"recent signal: {s.get('event_date', '')} {s.get('category', '')}: {s.get('headline', '')}")
    if feed.get("total_signals_count") is not None:
        lines.append(f"live signals in the last 12 months: {feed['total_signals_count']}")
    grid = _w(features, "stakeholder_contacts_grid")
    # Senior contacts by seniority, as the page shows it - not by influence,
    # which the client agreed not to show.
    senior = [c for c in grid.get("contacts") or [] if isinstance(c, dict)
              and c.get("seniority_band") in ("C-Suite", "VP")]
    for c in senior[:8]:
        lines.append(f"senior contact: {c.get('full_name', '')}, {c.get('title', '')}")
    if grid.get("total_contacts_count") is not None:
        lines.append(f"contacts on the dashboard: {grid['total_contacts_count']}")
    if len(lines) < 3:
        return None
    text = "\n".join(lines)[:MAX_CHARS * 2]
    return {
        "chunk_id": _id(account["id"], "account_overview"),
        "account_id": account["id"], "account_name": account["name"],
        "feature_key": "account_overview", "widget_key": "account_overview",
        "section": "Account Overview", "item": "overview of the account",
        "text": text, "content_hash": hashlib.sha1(text.encode()).hexdigest(),
        "source_updated_at": "",
    }


def account_chunks(account: dict, features: dict) -> list:
    """Every chunk of one account. `features` is feature_key -> the widget list
    the dashboard API returns for it."""
    features = _join_duplicates(features)
    names = id_names(features)
    digest = digest_chunk(account, features)
    out = [digest] if digest else []
    for feature_key, widgets in features.items():
        if not isinstance(widgets, list):
            continue
        for w in widgets:
            out.extend(widget_chunks(account, feature_key, w, names))
    # A widget shown on two pages (hiring_postings_summary) is indexed once.
    seen, unique = set(), []
    for c in out:
        if c["chunk_id"] not in seen:
            seen.add(c["chunk_id"])
            unique.append(c)
    return unique
