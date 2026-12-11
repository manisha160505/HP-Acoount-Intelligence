"""Ask one question across several accounts (the multi-account RAG chat).

GET  /api/v1/portfolio-chat/status  -> {"enabled": bool}
POST /api/v1/portfolio-chat/ask     {question, account_ids, history}

Off unless RAG_CHAT_ENABLED=1 and the Vertex collection is configured
(RAG_GCP_PROJECT, RAG_COLLECTION): the UI hides the entry point when off.

The account list is checked on the server (rag/access.py): every id must be
one of the user's accounts, or the whole request fails as "not found". A
failed answer is a 200 with the "try a narrower question" reply, never a 500.
"""

import logging
import os

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from app.core.deps import require_user_role
from app.errors import APIError, ErrorCode
from app.services.rag.access import MAX_ACCOUNTS, allowed_account_ids

log = logging.getLogger(__name__)

router = APIRouter(prefix="/portfolio-chat", tags=["Portfolio chat"])

MAX_HISTORY = 10


class Turn(BaseModel):
    role: str = Field(pattern="^(user|assistant)$")
    content: str = Field(max_length=8000)


class AskRequest(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    account_ids: list[str] = Field(min_length=1, max_length=MAX_ACCOUNTS)
    history: list[Turn] = Field(default_factory=list, max_length=50)


def enabled() -> bool:
    return (os.environ.get("RAG_CHAT_ENABLED", "").strip() == "1"
            and bool(os.environ.get("RAG_GCP_PROJECT", "").strip()))


@router.get("/status")
def status(_user: dict = Depends(require_user_role)):
    return {"enabled": enabled()}


@router.post("/ask")
def ask(body: AskRequest, user: dict = Depends(require_user_role)):
    if not enabled():
        raise APIError(ErrorCode.RESOURCE_NOT_FOUND, "Not available.")
    ids = allowed_account_ids(user, body.account_ids)
    from app.services.rag import answer as rag_answer  # cloud clients load on first use

    history = [t.model_dump() for t in body.history[-MAX_HISTORY:]]
    try:
        r = rag_answer.ask(body.question.strip(), ids, history=history)
    except Exception:
        log.exception("portfolio chat failed (%d accounts)", len(ids))
        return {"answer": rag_answer.FAILED_REPLY, "sources": [], "accounts_searched": 0,
                "category": "error", "repair": {}, "ms": 0}
    repair = r.get("repair") or {}
    return {
        "answer": r.get("answer_text", r["answer"]),
        "sources": r["sources"],
        "category": r["rewritten"].get("category"),
        "accounts_searched": len(r.get("focus") or ids) if r["sources"] or r.get("evidence") else 0,
        "repair": {"retried": bool(repair.get("retried")),
                   "dropped": len(repair.get("dropped") or []),
                   "refused": bool(repair.get("refused"))},
        "ms": r.get("total_ms", 0),
    }
