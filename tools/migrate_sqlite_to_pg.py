"""Copy existing SQLite data (params.db + telemetry) into PostgreSQL.

Safe to re-run: rows that already exist are skipped.

    python -m tools.migrate_sqlite_to_pg                       # defaults below
    python -m tools.migrate_sqlite_to_pg --params-db server/data/params.db \
        --telemetry-db ~/.ufameasy/telemetry/ufameasy_sys.u5d --device-id device_001

The target is DATABASE_URL (environment or .env).  The schema is migrated to
the latest version first.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(REPO_ROOT / ".env", override=False)

from sqlalchemy import Float, Integer, text  # noqa: E402
from sqlalchemy.dialects.postgresql import insert as pg_insert  # noqa: E402

from server import db, schema  # noqa: E402

BATCH = 1000


def _coerce_row(table, row: dict) -> dict:
    out = {}
    for column in table.columns:
        if column.name not in row:
            continue
        value = row[column.name]
        type_ = type(column.type)
        if column.name == "payload" and table is schema.telemetry_events:
            # Pass the parsed object: the JSONB column type serialises it once.
            # (Passing the JSON text would store a quoted JSON *string*.)
            value = json.loads(_json_text(value))
        elif type_ is Integer:
            value = db._as_int(value)
        elif type_ is Float:
            value = db._as_float(value)
        else:
            value = db._clean_text(value)
        out[column.name] = value
    return out


def _json_text(value):
    if value is None:
        return "{}"
    value = str(value).replace("\x00", "")
    try:
        json.loads(value)
        return value
    except ValueError:
        return json.dumps(value)


def _sqlite_rows(path: Path, table_name: str):
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table_name,)
        ).fetchone()
        if not exists:
            return
        cursor = conn.execute(f'SELECT * FROM "{table_name}" ORDER BY rowid')
        while True:
            chunk = cursor.fetchmany(BATCH)
            if not chunk:
                break
            yield [dict(r) for r in chunk]
    finally:
        conn.close()


def _existing_keys(conn, table: str, column: str) -> set:
    return {r[0] for r in conn.execute(text(f'SELECT "{column}" FROM {table}'))}


def _count(conn, table) -> int:
    return int(conn.execute(text(f"SELECT COUNT(*) FROM {table.name}")).scalar())


def _reset_sequence(conn, table) -> None:
    pk = list(table.primary_key.columns)
    if len(pk) != 1 or type(pk[0].type) is not Integer:
        return
    col = pk[0].name
    conn.execute(text(
        f"SELECT setval(pg_get_serial_sequence('{table.name}', '{col}'), "
        f"COALESCE((SELECT MAX(\"{col}\") FROM {table.name}), 0) + 1, false)"
    ))


def migrate_main(engine, params_db: Path) -> None:
    with engine.begin() as conn:
        for table in schema.MAIN_TABLES:
            if table.name in ("companies", "sites"):
                continue
            before, skipped = _count(conn, table), 0
            # Foreign keys: only keep rows whose parent exists in PostgreSQL.
            fk_checks = []
            for fk in table.foreign_keys:
                if fk.column.table.name in ("companies", "sites"):
                    continue
                fk_checks.append((fk.parent.name, fk.column.table.name, fk.column.name))
            for chunk in _sqlite_rows(params_db, table.name):
                rows = [_coerce_row(table, r) for r in chunk]
                if table is schema.sessions:
                    # Sessions may reference devices that never registered.
                    for device_id in {r.get("device_id") for r in rows if r.get("device_id")}:
                        conn.execute(
                            pg_insert(schema.devices).values(device_id=device_id, name=device_id)
                            .on_conflict_do_nothing()
                        )
                for column, parent, parent_col in fk_checks:
                    parents = _existing_keys(conn, parent, parent_col)
                    kept = [r for r in rows if r.get(column) is None or r.get(column) in parents]
                    skipped += len(rows) - len(kept)
                    rows = kept
                if rows:
                    conn.execute(pg_insert(table).on_conflict_do_nothing(), rows)
            _reset_sequence(conn, table)
            print(f"  {table.name:<22} new rows {_count(conn, table) - before:>8}   skipped (orphans) {skipped}")


def migrate_telemetry(engine, telemetry_db: Path, device_id: str | None) -> None:
    table = schema.telemetry_events
    with engine.begin() as conn:
        before = _count(conn, table)
        for chunk in _sqlite_rows(telemetry_db, "telemetry_events"):
            rows = []
            for raw in chunk:
                legacy_id = raw.pop("id", None)
                row = _coerce_row(table, raw)
                row.pop("id", None)
                if not row.get("event_id"):
                    row["event_id"] = f"legacy-{telemetry_db.name}-{legacy_id}"
                row["device_id"] = row.get("device_id") or device_id
                rows.append(row)
            if rows:
                conn.execute(pg_insert(table).on_conflict_do_nothing(index_elements=["event_id"]), rows)
        print(f"  {'telemetry_events':<22} new rows {_count(conn, table) - before:>8}")


def repair_double_encoded_payloads(engine) -> int:
    """Fix rows whose payload was stored as a JSON string holding JSON (older tool versions)."""
    with engine.begin() as conn:
        result = conn.execute(text(
            "UPDATE telemetry_events SET payload = (payload #>> '{}')::jsonb "
            "WHERE jsonb_typeof(payload) = 'string' AND (payload #>> '{}') IS JSON"
        ))
        return max(result.rowcount, 0)


def main() -> int:
    from server import customer_config

    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--params-db", type=Path, default=db.DB_PATH)
    parser.add_argument("--telemetry-db", type=Path, default=customer_config.TELEMETRY_DB_PATH)
    parser.add_argument("--device-id", default=os.getenv("UFAM_CUSTOMER_DEVICE_ID") or None,
                        help="device_id stamped on migrated telemetry rows")
    args = parser.parse_args()

    if not db.using_postgres():
        print("DATABASE_URL is not a PostgreSQL URL; nothing to migrate into.", file=sys.stderr)
        return 2
    db.run_migrations()
    engine = db.get_engine()

    if args.params_db.is_file():
        print(f"Main data from {args.params_db}")
        migrate_main(engine, args.params_db)
    else:
        print(f"Skipping main data: {args.params_db} not found")
    telemetry = args.telemetry_db.expanduser()
    if telemetry.is_file():
        print(f"Telemetry from {telemetry}")
        migrate_telemetry(engine, telemetry, args.device_id)
    else:
        print(f"Skipping telemetry: {telemetry} not found")
    print(f"  repaired payloads: {repair_double_encoded_payloads(engine)}")
    print("Done.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
