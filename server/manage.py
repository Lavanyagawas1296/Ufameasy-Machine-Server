"""Administration commands.

    python -m server.manage migrate
        Apply database migrations (also done automatically at server start).

    python -m server.manage seed-tenant --company "PGP Glass" --site "Main Site" --device device_001
        Create a company and site (if missing) and assign a machine to it.

    python -m server.manage list-devices

    python -m server.manage share-device --device device_001 --company "Unnati 5D"
    python -m server.manage unshare-device --device device_001 --company "Unnati 5D"
        Let a second company see a machine it does not own, and undo it.

    python -m server.manage create-user --username "Unnati 5d" --role super_admin
    python -m server.manage create-user --username pgp_viewer --role customer_viewer --company "PGP Glass"
        Roles: super_admin, operator, customer_admin, customer_operator, customer_viewer.
        The password is asked for (never pass it on the command line).

    python -m server.manage set-password --username "Unnati 5d"
    python -m server.manage deactivate-user --username pgp_viewer
    python -m server.manage activate-user --username pgp_viewer
    python -m server.manage list-users
"""

from __future__ import annotations

import argparse
import getpass
import sys
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent.parent / ".env", override=False)

from server import db, security  # noqa: E402


def _cmd_migrate(_args) -> int:
    if not db.using_postgres():
        print("DATABASE_URL is not set to PostgreSQL; SQLite schema is created at server start.")
        return 0
    db.run_migrations()
    print("Database is at the latest schema version.")
    return 0


def _cmd_seed_tenant(args) -> int:
    db.init_db()
    company_id = db.ensure_company(args.company)
    site_id = db.ensure_site(company_id, args.site)
    for device_id in args.device or ():
        db.assign_device(device_id, company_id, site_id)
    print(f"Company '{args.company}' (id {company_id}), site '{args.site}' (id {site_id})"
          + (f", devices: {', '.join(args.device)}" if args.device else ""))
    return 0


def _cmd_list_devices(_args) -> int:
    shares: dict[str, list[str]] = {}
    for share in db.list_device_shares():
        shares.setdefault(share["device_id"], []).append(share["company"])
    for row in db.list_devices():
        shared = shares.get(row["device_id"])
        print(f"{row['device_id']:<20} company={row.get('company_id')} site={row.get('site_id')} "
              f"last_seen={row.get('last_seen')}" + (f" shared with: {', '.join(shared)}" if shared else ""))
    return 0


def _cmd_share_device(args, share: bool) -> int:
    db.init_db()
    company = next((c for c in db.list_companies()
                    if c["name"].casefold() == args.company.strip().casefold()), None)
    if company is None:
        print(f"Unknown company: {args.company}")
        return 1
    if not db.device_exists(args.device):
        print(f"Unknown device: {args.device}")
        return 1
    if share:
        db.share_device(args.device, company["company_id"])
        print(f"{args.device} is now also visible to {company['name']}")
    elif db.unshare_device(args.device, company["company_id"]):
        print(f"{args.device} is no longer shared with {company['name']}")
    else:
        print(f"{args.device} was not shared with {company['name']}")
    return 0


def _cmd_set_device_name(args) -> int:
    from server import db

    if not db.device_exists(args.device):
        print(f"Unknown device: {args.device}")
        return 1
    with db.transaction() as conn:
        conn.execute("UPDATE devices SET name = ? WHERE device_id = ?", (args.name.strip(), args.device))
    print(f"{args.device} is now shown as \"{args.name.strip()}\"")
    return 0


def _ask_password() -> str:
    from server import security

    while True:
        first = getpass.getpass("Password (min %d characters): " % security.MIN_PASSWORD_LENGTH)
        try:
            security.validate_password(first)
        except ValueError as exc:
            print(exc)
            continue
        if getpass.getpass("Repeat password: ") != first:
            print("Passwords do not match.")
            continue
        return first


def _company_id(name: str | None) -> int | None:
    if not name:
        return None
    for company in db.list_companies():
        if company["name"].casefold() == name.casefold():
            return int(company["company_id"])
    raise SystemExit(f"Company {name!r} not found. Create it with: seed-tenant --company {name!r}")


def _cmd_create_user(args) -> int:
    from server import security

    db.init_db()
    company_id = _company_id(args.company)
    try:
        security.validate_role(args.role, company_id)
    except ValueError as exc:
        raise SystemExit(str(exc))
    if db.get_user_with_hash(args.username):
        raise SystemExit(f"User {args.username!r} already exists.")
    try:
        user_id = db.create_user(args.username, security.hash_password(_ask_password()), args.role,
                                 company_id, args.display_name)
    except db.UserLimitReached as exc:
        raise SystemExit(security.user_limit_message(exc, for_provider=True))
    db.add_audit("user_created", username="cli", target=args.username,
                 detail={"role": args.role, "company_id": company_id})
    print(f"Created {args.role} {args.username!r} (id {user_id}).")
    return 0


def _find_user(username: str) -> dict:
    user = db.get_user_with_hash(username)
    if user is None:
        raise SystemExit(f"User {username!r} not found.")
    return user


def _cmd_set_password(args) -> int:
    from server import security

    user = _find_user(args.username)
    db.update_user(user["user_id"], password_hash=security.hash_password(_ask_password()))
    security.forget_user_sessions(user["user_id"])
    db.add_audit("user_changed", username="cli", target=user["username"], detail={"password_reset": True})
    print("Password changed; existing sessions were signed out.")
    return 0


def _set_active(args, active: bool) -> int:
    from server import security

    user = _find_user(args.username)
    # The CLI acts as the super admin: deactivating locks the account against
    # the company admin, activating unlocks it.
    try:
        db.update_user(user["user_id"], is_active=active, locked_by_admin=not active)
    except db.UserLimitReached as exc:
        raise SystemExit(security.user_limit_message(exc, for_provider=True))
    if not active:
        security.forget_user_sessions(user["user_id"])
    db.add_audit("user_changed", username="cli", target=user["username"], detail={"is_active": active})
    print(f"{user['username']!r} is now {'active' if active else 'deactivated'}.")
    return 0


def _cmd_list_users(_args) -> int:
    companies = {c["company_id"]: c["name"] for c in db.list_companies()}
    for user in db.list_users():
        print(f"{user['username']:<24} {user['role']:<16} company={companies.get(user['company_id'], '-'):<16} "
              f"active={bool(user['is_active'])} last_login={user.get('last_login_at') or '-'}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m server.manage", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("migrate").set_defaults(func=_cmd_migrate)
    seed = sub.add_parser("seed-tenant")
    seed.add_argument("--company", required=True)
    seed.add_argument("--site", default="Main Site")
    seed.add_argument("--device", action="append", help="device id (repeatable)")
    seed.set_defaults(func=_cmd_seed_tenant)
    sub.add_parser("list-devices").set_defaults(func=_cmd_list_devices)
    for name, share in (("share-device", True), ("unshare-device", False)):
        cmd = sub.add_parser(name)
        cmd.add_argument("--device", required=True)
        cmd.add_argument("--company", required=True)
        cmd.set_defaults(func=lambda a, share=share: _cmd_share_device(a, share))
    rename = sub.add_parser("set-device-name", help="friendly name shown in the device dropdown")
    rename.add_argument("--device", required=True)
    rename.add_argument("--name", required=True)
    rename.set_defaults(func=_cmd_set_device_name)
    create = sub.add_parser("create-user")
    create.add_argument("--username", required=True)
    create.add_argument("--role", required=True,
                        choices=list(security.ROLES))
    create.add_argument("--company", help="company name (customer roles only)")
    create.add_argument("--display-name")
    create.set_defaults(func=_cmd_create_user)
    for name, func in (("set-password", _cmd_set_password),
                       ("deactivate-user", lambda a: _set_active(a, False)),
                       ("activate-user", lambda a: _set_active(a, True))):
        cmd = sub.add_parser(name)
        cmd.add_argument("--username", required=True)
        cmd.set_defaults(func=func)
    sub.add_parser("list-users").set_defaults(func=_cmd_list_users)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
