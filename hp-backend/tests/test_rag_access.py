"""The chat's account list is decided on the server (services/rag/access.py).

Run: python -m pytest tests/test_rag_access.py -v
"""

import pytest

from app.errors import APIError
from app.services.rag.access import allowed_account_ids
from auth_harness import add_user

pytest_plugins = ["auth_harness"]


def _account(db, name, status="active"):
    return str(db["accounts"].insert_one({"name": name, "status": status}).inserted_id)


def test_a_seller_asks_about_their_own_accounts(db):
    a, b = _account(db, "Astra"), _account(db, "Jabil")
    seller = add_user(db, "seller@example.com", account_ids=[a, b])
    assert allowed_account_ids(seller, [b, a, a]) == [b, a]


def test_one_account_that_is_not_theirs_fails_the_question(db):
    mine, theirs = _account(db, "Mine"), _account(db, "Theirs")
    seller = add_user(db, "seller@example.com", account_ids=[mine])
    with pytest.raises(APIError) as err:
        allowed_account_ids(seller, [mine, theirs])
    assert err.value.code.value == "ACCOUNT_NOT_FOUND"


def test_an_empty_selection_is_refused(db):
    seller = add_user(db, "seller@example.com", account_ids=[])
    with pytest.raises(APIError):
        allowed_account_ids(seller, [])


def test_an_admin_may_ask_about_any_account(db):
    a = _account(db, "Astra")
    admin = add_user(db, "admin@example.com", role="admin")
    assert allowed_account_ids(admin, [a]) == [a]
