"""My Accounts: one row per account the user can open, for the consolidated view.

Each row is read from the committed widgets, as the dashboard reads them: the
urgency score through `urgency_of` (none when withheld), the HP plays from the
Opportunity Map in their dashboard order, each with its products and first
piece of account evidence, and the latest Live Signal. A page hidden for an
account (config/account_overrides.yaml) contributes nothing.
"""

import re

from bson import ObjectId

from app.config import account_overrides
from app.core.deps import is_admin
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


def _evidence(play: dict) -> dict | None:
    for ev in play.get("account_evidence") or []:
        if isinstance(ev, dict) and (ev.get("quote") or ev.get("statement")):
            return {"quote": ev.get("quote") or "", "statement": ev.get("statement") or "",
                    "kind": "Trigger" if ev.get("kind") == "trigger" else "Account evidence"}
    return None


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
            cat = str(p.get("category_label") or p.get("play_key") or "").upper()
            listed.append({"category": CATEGORY_LABELS.get(cat, cat.title()), "title": p["title"],
                           "priority": p.get("priority") or "",
                           "products": [x for x in p.get("hp_products") or [] if x],
                           "evidence": _evidence(p)})
        m = _COUNTRY.search(name)
        out.append({
            "id": a, "name": name,
            "country": _COUNTRIES.get(m.group(1), m.group(1)) if m else "",
            "urgency_score": score, "urgency_max_score": max_score,
            "plays": listed,
            "latest_signal": _latest_signal(_data(news.get(a), name, "news_signals_feed",
                                                  "recent_news_signals")),
        })
    return out
