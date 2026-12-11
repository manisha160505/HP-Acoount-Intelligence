import re
from datetime import UTC, datetime

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.config import account_overrides
from app.core.deps import is_admin, require_admin_role, require_super_admin, require_user_role
from app.database.mongodb import get_db
from app.schemas.account import (
    AccountCreate,
    AccountResponse,
    AccountStatusUpdate,
    UserAccountResponse,
)
from app.services.regen import store as widget_store

router = APIRouter(prefix="/accounts", tags=["Account Management"])

def serialize_account(doc: dict) -> dict:
    return {
        "id": str(doc["_id"]),
        "name": doc["name"],
        "status": doc.get("status", "active"),
        "created_at": doc["created_at"].isoformat() if isinstance(doc.get("created_at"), datetime) else str(doc.get("created_at", "")),
        "updated_at": doc["updated_at"].isoformat() if isinstance(doc.get("updated_at"), datetime) else str(doc.get("updated_at", "")),
        # From config/account_overrides.yaml: the dashboard drops these from
        # the sidebar. Sorted so the response is stable.
        "hidden_features": sorted(account_overrides.hidden_features(doc["name"])),
    }

def urgency_of(widget: dict | None) -> tuple[int | None, int | None]:
    """(score, max_score) as the Executive Dashboard reads them: only from an
    available or partial widget, and None when the score was withheld."""
    if not widget or widget.get("status") not in ("available", "partial"):
        return None, None
    data = widget.get("data") or {}
    return data.get("score"), data.get("max_score")


@router.get("/user-list", response_model=list[UserAccountResponse])
def list_active_accounts_for_user(
    current_user: dict = Depends(require_user_role)
):
    db = get_db()
    query = {"status": "active"}
    if not is_admin(current_user["role"]):
        # A seller sees only the accounts assigned to them. None assigned is an
        # empty list, which the picker shows as "no accounts assigned".
        query["_id"] = {"$in": [ObjectId(a) for a in current_user["account_ids"]
                                if ObjectId.is_valid(a)]}
    docs = list(db["accounts"].find(query).sort("name", 1))
    # Read, never computed: the score is whatever the last generation
    # committed, so the picker and the dashboard cannot disagree.
    widgets = widget_store.committed_many(
        db, [str(d["_id"]) for d in docs], "exec_urgency_score")
    out = []
    for doc in docs:
        score, max_score = urgency_of(widgets.get(str(doc["_id"])))
        out.append(serialize_account(doc)
                   | {"urgency_score": score, "urgency_max_score": max_score})
    return out

@router.get("", response_model=list[AccountResponse])
def list_accounts(
    search: str | None = Query(None, description="Search accounts by company name"),
    current_user: dict = Depends(require_admin_role)
):
    db = get_db()
    query = {}
    if search and search.strip():
        regex_pattern = re.escape(search.strip())
        query["name"] = {"$regex": regex_pattern, "$options": "i"}
    if current_user["role"] != "super_admin":
        # A hidden account is out of use for HP's admins as for its sellers:
        # only BridgeAI, who hides and shows accounts, still lists it.
        query["status"] = {"$ne": "hidden"}

    cursor = db["accounts"].find(query).sort("updated_at", -1)
    return [serialize_account(doc) for doc in cursor]

@router.post("", response_model=AccountResponse, status_code=status.HTTP_201_CREATED)
def create_account(
    account_in: AccountCreate,
    current_user: dict = Depends(require_super_admin)
):
    db = get_db()
    account_name = account_in.name.strip()

    # Check for duplicate name (case-insensitive)
    existing = db["accounts"].find_one({"name": {"$regex": f"^{re.escape(account_name)}$", "$options": "i"}})
    if existing:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"An account with the name '{account_name}' already exists."
        )

    now = datetime.now(UTC)
    new_doc = {
        "name": account_name,
        "status": "active",
        "created_at": now,
        "updated_at": now
    }

    result = db["accounts"].insert_one(new_doc)
    new_doc["_id"] = result.inserted_id

    return serialize_account(new_doc)

@router.get("/{account_id}", response_model=AccountResponse)
def get_account(
    account_id: str,
    current_user: dict = Depends(require_admin_role)
):
    if not ObjectId.is_valid(account_id):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid account ID format")

    db = get_db()
    account = db["accounts"].find_one({"_id": ObjectId(account_id)})
    if not account:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Account not found")

    return serialize_account(account)

@router.patch("/{account_id}", response_model=AccountResponse)
def update_account(
    account_id: str,
    account_in: AccountCreate,
    current_user: dict = Depends(require_super_admin)
):
    if not ObjectId.is_valid(account_id):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid account ID format")

    db = get_db()
    account_name = account_in.name.strip()

    # Check duplicate if name is changing
    existing = db["accounts"].find_one({
        "_id": {"$ne": ObjectId(account_id)},
        "name": {"$regex": f"^{re.escape(account_name)}$", "$options": "i"}
    })
    if existing:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"An account with the name '{account_name}' already exists."
        )

    now = datetime.now(UTC)
    updated = db["accounts"].find_one_and_update(
        {"_id": ObjectId(account_id)},
        {"$set": {"name": account_name, "updated_at": now}},
        return_document=True
    )

    if not updated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Account not found")

    return serialize_account(updated)

@router.patch("/{account_id}/status", response_model=AccountResponse)
def update_account_status(
    account_id: str,
    status_in: AccountStatusUpdate,
    current_user: dict = Depends(require_super_admin)
):
    if not ObjectId.is_valid(account_id):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid account ID format")

    db = get_db()
    now = datetime.now(UTC)
    updated = db["accounts"].find_one_and_update(
        {"_id": ObjectId(account_id)},
        {"$set": {"status": status_in.status, "updated_at": now}},
        return_document=True
    )

    if not updated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Account not found")

    # The chat index follows: a closed account's chunks are removed, a
    # reopened one is indexed again.
    from app.services.rag import indexer as rag_indexer
    rag_indexer.mark(db, account_id)
    return serialize_account(updated)
