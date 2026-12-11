"""Download dashboard pages as Excel (.xlsx) or CSV (.zip).

GET /api/v1/export?account_ids=a,b&features=x,y&format=xlsx|csv

- `account_ids`: the accounts to export; left out, every account the user can
  see. Each one is checked exactly as the dashboard checks it.
- `features`: the pages to export; left out, every exportable page.
- `format`: `xlsx` (one sheet per section, default) or `csv` (a zip, one CSV
  per section).

The data is what the dashboard page shows: the same read, the same hidden
pages and the same withheld scores.
"""

import logging
import re
import time
import unicodedata
from datetime import UTC, datetime
from urllib.parse import quote

from bson import ObjectId
from fastapi import APIRouter, Depends, Query
from fastapi.responses import Response

from app.api.v1.widgets import get_account_feature_widgets
from app.core.deps import _account_allowed, is_admin, require_user_role
from app.database.mongodb import get_db
from app.errors import APIError, ErrorCode
from app.services.export import tables, writer

log = logging.getLogger(__name__)

router = APIRouter(prefix="/export", tags=["Export"])

# The sidebar's labels (hp-frontend/src/lib/features.ts).
PAGE_LABELS = {
    "executive_dashboard": "Executive Dashboard",
    "recent_news_signals": "Live Signals",
    "intent_demand_signals": "Intent & Demand Signals",
    "stakeholder_map": "Stakeholder Map",
    "solution_narrative_opportunity_map": "Opportunity Map",
    "tech_landscape": "Technographic Map",
    "objection_playbook": "Objection Playbook",
}

# All pages for many accounts is built in one request: measured at about 1.3 s
# and 3 MB of memory per account. Above this, export one page at a time (a
# background job for "everything" is a follow-up).
MAX_ACCOUNTS_ALL_PAGES = 25

_TYPES = {
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "csv": "application/zip",
}


def _split(value: str | None) -> list:
    return [v.strip() for v in (value or "").split(",") if v.strip()]


def _my_accounts(user: dict) -> list:
    """Every active account the user can see, by name (the account picker's list)."""
    query: dict = {"status": "active"}
    if not is_admin(user["role"]):
        query["_id"] = {"$in": [ObjectId(a) for a in user.get("account_ids", ())
                                if ObjectId.is_valid(a)]}
    return [str(d["_id"]) for d in get_db()["accounts"].find(query, {"_id": 1}).sort("name", 1)]


def _filename(names: list, features: list, fmt: str) -> str:
    who = names[0] if len(names) == 1 else f"{len(names)} accounts"
    what = PAGE_LABELS[features[0]] if len(features) == 1 else "All pages"
    stem = re.sub(r'[\\/:*?"<>|]+', " ", f"{who} - {what} - {datetime.now(UTC):%Y-%m-%d}")
    stem = re.sub(r"\s+", " ", stem).strip()
    return f"{stem}.{'xlsx' if fmt == 'xlsx' else 'zip'}"


@router.get("")
def export(
    account_ids: str | None = Query(None, description="Comma-separated account ids; all of yours if left out"),
    features: str | None = Query(None, description="Comma-separated page keys; all pages if left out"),
    format: str = Query("xlsx", pattern="^(xlsx|csv)$"),
    current_user: dict = Depends(require_user_role),
):
    pages = _split(features) or list(tables.EXPORTABLE_FEATURES)
    unknown = [p for p in pages if p not in tables.EXPORTABLE_FEATURES]
    if unknown:
        raise APIError(ErrorCode.INVALID_PARAMETER,
                       f"These pages cannot be exported: {', '.join(unknown)}")
    ids = _split(account_ids)
    if ids:
        for a in ids:   # one account that is not theirs fails the whole request
            _account_allowed(current_user, a)
    else:
        ids = []
        for a in _my_accounts(current_user):
            try:
                ids.append(_account_allowed(current_user, a) and a)
            except APIError:   # hidden from sellers
                continue
    if not ids:
        raise APIError(ErrorCode.ACCOUNT_NOT_FOUND, "No accounts to export.")
    if len(ids) > MAX_ACCOUNTS_ALL_PAGES and len(pages) > 1:
        raise APIError(ErrorCode.INVALID_PARAMETER,
                       f"That is too large to build at once ({len(ids)} accounts, "
                       f"{len(pages)} pages). Export one page for all your accounts, or "
                       f"all pages for up to {MAX_ACCOUNTS_ALL_PAGES} accounts.")

    t0 = time.time()
    names = {str(d["_id"]): d.get("name", "") for d in get_db()["accounts"].find(
        {"_id": {"$in": [ObjectId(a) for a in ids if ObjectId.is_valid(a)]}}, {"name": 1})}
    out = []
    for a in ids:
        for page in pages:
            widgets = get_account_feature_widgets(a, page, current_user)
            out += [(sheet, PAGE_LABELS[page], rows, section)
                    for sheet, section, rows in tables.page_tables(names.get(a, a), widgets)]
    title = (f"HP Account Intelligence export - {len(ids)} account(s), "
             f"{', '.join(PAGE_LABELS[p] for p in pages)}")
    notes = [f"Exported {datetime.now(UTC):%Y-%m-%d %H:%M} UTC by {current_user.get('email', '')}",
             "Each row starts with the account it belongs to. Links open the source.",
             f"An account below the 60% data-coverage threshold shows: {tables.NOT_SCORED}."]
    body = (writer.xlsx if format == "xlsx" else writer.csv_zip)(out, title, notes)
    log.info("export: %s accounts, %s pages, %s tables, %s bytes, %.1fs",
             len(ids), len(pages), len(out), len(body), time.time() - t0)
    filename = _filename([names.get(a, a) for a in ids], pages, format)
    return Response(content=body, media_type=_TYPES[format], headers={
        "Content-Disposition": content_disposition(filename),
        "Access-Control-Expose-Headers": "Content-Disposition"})


def content_disposition(filename: str) -> str:
    """The attachment header for any account name. Headers are Latin-1, so a
    name with an en dash or in Japanese goes in `filename*` (UTF-8, RFC 6266 /
    5987), with an ASCII `filename` for a client that does not read it."""
    plain = re.sub("[–—]", "-", filename)                        # en / em dash
    plain = unicodedata.normalize("NFKD", plain)
    plain = "".join(ch for ch in plain if not unicodedata.combining(ch))   # e-acute -> e
    plain = re.sub(r'[^\x20-\x7e]|["\\]', "_", plain)
    return f"attachment; filename=\"{plain}\"; filename*=UTF-8''{quote(filename, safe='')}"
