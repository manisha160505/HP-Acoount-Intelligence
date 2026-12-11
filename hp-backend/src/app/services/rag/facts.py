"""The figures the multi-account chat computes with, read from the widgets.

The portfolio summary (urgency ranking, average, #1 plays counted by product,
category intent rankings) and the unscored-score guard work from these, not
from chunk text: a change to how a chunk is worded cannot make a score drop
out without an error.

Two sources, same shape:
- `from_widget_store`: the app - the committed widgets, read exactly as the
  Executive Dashboard and the account picker read them (`urgency_of`).
- `from_features`: the test kit - the widget lists the dashboard API returned.
"""

from app.api.v1.accounts import urgency_of

KEYS = ("exec_urgency_score", "opportunity_narrative_plays", "intent_category_summary")


def _data(widget) -> dict:
    if not isinstance(widget, dict) or widget.get("status") not in ("available", "partial"):
        return {}
    return widget.get("data") or {}


def account_facts(account_name: str, widgets: dict) -> dict:
    """{account_name, score (None when withheld), max_score, play1, play1_priority,
    play1_products, intent {category: score}} from widget_key -> widget."""
    score, max_score = urgency_of(widgets.get("exec_urgency_score"))
    plays = _data(widgets.get("opportunity_narrative_plays")).get("opportunity_plays") or []
    p1 = next((p for p in plays if isinstance(p, dict) and p.get("title")), None) or {}
    products = p1.get("hp_products") or []
    if isinstance(products, list):
        products = ", ".join(str(x) for x in products)
    intent = {}
    for c in _data(widgets.get("intent_category_summary")).get("hp_categories") or []:
        prim = (c.get("primary") or {}) if isinstance(c, dict) else {}
        if isinstance(c, dict) and c.get("category") and prim.get("score") is not None:
            intent[str(c["category"])] = prim["score"]
    return {"account_name": account_name, "score": score, "max_score": max_score or 100,
            "play1": p1.get("title"), "play1_priority": p1.get("priority"),
            "play1_products": products or None, "intent": intent}


def from_widget_store(account_ids, names: dict) -> dict:
    """account_id -> facts, from the committed widgets (three reads in all)."""
    from app.database.mongodb import get_db
    from app.services.regen import store as widget_store

    db = get_db()
    by_key = {k: widget_store.committed_many(db, list(account_ids), k) for k in KEYS}
    return {a: account_facts(names.get(a, a), {k: by_key[k].get(a) for k in KEYS})
            for a in account_ids}


def from_features(account_name: str, features: dict) -> dict:
    """Facts from feature_key -> widget list, as the dashboard API returns it."""
    widgets = {}
    for ws in features.values():
        for w in ws if isinstance(ws, list) else []:
            if isinstance(w, dict) and w.get("widget_key") in KEYS:
                widgets.setdefault(w["widget_key"], w)
    return account_facts(account_name, widgets)
