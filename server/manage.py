"""Administration commands.

    python -m server.manage migrate
        Apply database migrations (also done automatically at server start).

    python -m server.manage seed-tenant --company "PGP Glass" --site "Main Site" --device device_001
        Create a company and site (if missing) and assign a machine to it.

    python -m server.manage list-devices
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent.parent / ".env", override=False)

from server import db  # noqa: E402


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
    for row in db.list_devices():
        print(f"{row['device_id']:<20} company={row.get('company_id')} site={row.get('site_id')} "
              f"last_seen={row.get('last_seen')}")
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
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
