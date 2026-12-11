"""The accounts a chat question may search, decided on the server.

The client's list is a request, never trusted on its own: every id must be one
of the user's allowed accounts (a seller's assigned accounts, every active
account for an admin, nothing hidden from sellers), checked exactly as the
dashboard checks a page (`_account_allowed`). One id outside that list fails
the whole request with the same "not found" a missing account gets.
"""

from app.core.deps import _account_allowed
from app.errors import APIError, ErrorCode

MAX_ACCOUNTS = 250   # every account in the programme, with room


def allowed_account_ids(user: dict, requested) -> list:
    ids = list(dict.fromkeys(str(a).strip() for a in requested or [] if str(a).strip()))
    if not ids:
        raise APIError(ErrorCode.MISSING_PARAMETER, "Select at least one account.")
    if len(ids) > MAX_ACCOUNTS:
        raise APIError(ErrorCode.INVALID_PARAMETER, "Too many accounts in one question.")
    for a in ids:
        _account_allowed(user, a)       # raises ACCOUNT_NOT_FOUND
    return ids
