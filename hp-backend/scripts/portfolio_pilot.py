"""Switch "My Accounts and Ask across accounts" on or off for one user.

The view is piloted with the client before anyone else sees it: it shows only
for users with `portfolio_view: true` (and only where RAG_CHAT_ENABLED=1).
Create the user first on the admin Users page, assigning the pilot accounts
there; this script only switches the view and checks the assignment.

    python scripts/portfolio_pilot.py show  --email pilot@example.com
    python scripts/portfolio_pilot.py on    --email pilot@example.com --apply
    python scripts/portfolio_pilot.py off   --email pilot@example.com --apply
    python scripts/portfolio_pilot.py list
"""

import argparse
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from bson import ObjectId

from app.database.mongodb import get_db


def _user(db, email: str) -> dict:
    user = db["users"].find_one({"email": email.strip().lower()})
    if not user:
        sys.exit(f"No user {email}. Create it on the admin Users page first.")
    return user


def show(db, user: dict) -> None:
    ids = [ObjectId(a) for a in user.get("account_ids") or [] if ObjectId.is_valid(str(a))]
    names = {str(d["_id"]): (d["name"], d.get("status")) for d in db["accounts"].find({"_id": {"$in": ids}})}
    print(f"{user['email']} role={user['role']} portfolio_view={bool(user.get('portfolio_view'))}")
    print(f"{len(ids)} assigned account(s):")
    for a in user.get("account_ids") or []:
        name, st = names.get(str(a), ("(no such account)", "-"))
        print(f"  {a}  {name}  [{st}]")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("command", choices=["show", "on", "off", "list"])
    p.add_argument("--email")
    p.add_argument("--apply", action="store_true", help="write; without it, a dry run")
    args = p.parse_args()
    db = get_db()
    if args.command == "list":
        for u in db["users"].find({"portfolio_view": True}, {"email": 1, "role": 1}):
            print(u["email"], u["role"])
        return
    if not args.email:
        sys.exit("--email is required")
    user = _user(db, args.email)
    if args.command == "show":
        show(db, user)
        return
    want = args.command == "on"
    if not args.apply:
        print(f"would set portfolio_view={want} for {user['email']}; add --apply")
        show(db, user)
        return
    db["users"].update_one({"_id": user["_id"]}, {"$set": {"portfolio_view": want}})
    show(db, _user(db, args.email))


if __name__ == "__main__":
    main()
