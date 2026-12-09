#!/usr/bin/env python3
"""
Cabour SQLite to PostgreSQL Safe Migration Tool
===============================================
Performs a safe, transactional one-time data migration from the local
Cabour SQLite database to the Render PostgreSQL database.

Features:
- Strict transactional execution (atomic commit or full rollback)
- Source database opened read-only (zero risk of modifying local data)
- Preserves primary keys and foreign key relationships
- Safely updates the Render bootstrap admin account (no duplicates)
- Aborts if unexpected records are detected in destination database
- Synchronizes all PostgreSQL sequence counters post-migration
- Pre-migration and post-migration record count verification
- Safe Dry-Run mode (--dry-run)
- Credential masking (never prints secrets or passwords)
"""

import os
import sys
import argparse
import sqlite3
import re
from datetime import datetime
from typing import Dict, Any, List, Tuple

# Add current directory to path to access app and models
BASE_DIR = os.path.abspath(os.path.dirname(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)


TABLE_ORDER = [
    "accounts",
    "allowed_locations",
    "rides",
    "otps",
    "saved_places",
    "feedback",
    "device_tokens",
]

BOOLEAN_COLUMNS = {
    "accounts": {"phone_verified", "email_verified", "profile_completed", "removed"},
    "rides": {"live_visible_to_user", "payment_done"},
    "otps": {"verified", "used"},
}

DATETIME_COLUMNS = {
    "accounts": {"created_at"},
    "rides": {"live_updated_at", "created_at", "completed_at"},
    "saved_places": {"created_at", "updated_at"},
    "feedback": {"created_at"},
    "otps": {"created_at", "expires_at", "sent_at"},
    "device_tokens": {"created_at", "updated_at"},
}


def mask_url(url: str) -> str:
    """Masks password in database connection strings for safe display."""
    if not url:
        return "<none>"
    return re.sub(r":([^:@]+)@", ":****@", url)


def parse_datetime(val: Any):
    """Safely parse SQLite datetime strings or keep None."""
    if val is None or val == "":
        return None
    if isinstance(val, datetime):
        return val
    val_str = str(val).strip()
    # Handle common SQLite datetime formats
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(val_str, fmt)
        except ValueError:
            pass
    return val_str


def get_sqlite_data(sqlite_path: str) -> Tuple[Dict[str, List[Dict[str, Any]]], Dict[str, int]]:
    """Reads all records from the SQLite database using a read-only connection."""
    if not os.path.exists(sqlite_path):
        raise FileNotFoundError(f"Source SQLite database not found: {sqlite_path}")

    uri = f"file:{os.path.abspath(sqlite_path)}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()

    # Integrity check
    cursor.execute("PRAGMA integrity_check;")
    integrity = cursor.fetchall()
    if not integrity or integrity[0][0] != "ok":
        conn.close()
        raise ValueError(f"SQLite integrity check failed: {integrity}")

    data: Dict[str, List[Dict[str, Any]]] = {}
    counts: Dict[str, int] = {}

    for table in TABLE_ORDER:
        cursor.execute(f"SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name=?;", (table,))
        if cursor.fetchone()[0] == 0:
            data[table] = []
            counts[table] = 0
            continue

        cursor.execute(f"SELECT * FROM {table};")
        rows = cursor.fetchall()
        counts[table] = len(rows)

        table_rows = []
        for r in rows:
            row_dict = dict(r)
            # Cast booleans
            if table in BOOLEAN_COLUMNS:
                for col in BOOLEAN_COLUMNS[table]:
                    if col in row_dict and row_dict[col] is not None:
                        row_dict[col] = bool(row_dict[col])
            # Cast datetimes
            if table in DATETIME_COLUMNS:
                for col in DATETIME_COLUMNS[table]:
                    if col in row_dict and row_dict[col] is not None:
                        row_dict[col] = parse_datetime(row_dict[col])
            table_rows.append(row_dict)

        data[table] = table_rows

    conn.close()
    return data, counts


def run_migration(
    sqlite_path: str,
    target_url: str,
    dry_run: bool = False
) -> bool:
    """Executes the safe migration from SQLite to PostgreSQL."""
    print("=" * 65)
    print("Cabour SQLite -> PostgreSQL Safe Migration Tool")
    print("=" * 65)
    print(f"Source SQLite DB : {sqlite_path}")
    print(f"Target DB URL    : {mask_url(target_url)}")
    print(f"Mode             : {'DRY RUN (Simulation only)' if dry_run else 'LIVE MIGRATION'}")
    print("-" * 65)

    if not target_url:
        print("ERROR: Target database URL not provided.")
        print("Set TARGET_DATABASE_URL or RENDER_DATABASE_URL environment variable, or pass --target-url.")
        return False

    # Normalize target URL
    if target_url.startswith("postgres://"):
        target_url = target_url.replace("postgres://", "postgresql://", 1)

    # Auto-adapt to pg8000 if standard postgresql:// is given but psycopg2 is not installed
    if target_url.startswith("postgresql://") and not target_url.startswith("postgresql+"):
        try:
            import psycopg2  # noqa: F401
        except ImportError:
            try:
                import pg8000  # noqa: F401
                target_url = target_url.replace("postgresql://", "postgresql+pg8000://", 1)
            except ImportError:
                pass

    # 1. Read SQLite Source
    print("\n[Step 1/5] Inspecting source SQLite database...")
    try:
        source_data, source_counts = get_sqlite_data(sqlite_path)
    except Exception as e:
        print(f"FAILED to read SQLite source: {e}")
        return False

    print("Source database integrity check: PASSED (ok)")
    print("Source records found:")
    for tbl in TABLE_ORDER:
        print(f"  - {tbl:<20}: {source_counts.get(tbl, 0)} records")

    # 2. Connect to Target Database & Pre-flight Checks
    print("\n[Step 2/5] Connecting to target database and running pre-flight checks...")
    try:
        from sqlalchemy import create_engine, text
        from models import db

        engine = create_engine(target_url)
    except Exception as e:
        print(f"FAILED to initialize target database engine: {e}")
        return False

    # Ensure all tables exist on the destination engine
    try:
        db.metadata.create_all(bind=engine)
    except Exception as ddl_err:
        print(f"FAILED to verify/create destination tables: {ddl_err}")
        return False

    # Pre-flight destination data check
    destination_counts: Dict[str, int] = {}
    bootstrap_admin_found = False
    bootstrap_admin_id = None

    with engine.connect() as conn:
        for tbl in TABLE_ORDER:
            res = conn.execute(text(f"SELECT COUNT(*) FROM {tbl};")).scalar()
            destination_counts[tbl] = res or 0

        # Check existing accounts
        existing_accounts = conn.execute(text("SELECT id, role, email FROM accounts;")).fetchall()
        if existing_accounts:
            for acc in existing_accounts:
                acc_id, acc_role, acc_email = acc[0], acc[1], acc[2]
                if acc_role == "admin":
                    bootstrap_admin_found = True
                    bootstrap_admin_id = acc_id
                else:
                    # Non-admin accounts already exist in destination!
                    print(f"\nSAFETY ABORT: Unexpected account found in destination: ID={acc_id}, role={acc_role}, email={acc_email}")
                    print("Destination database is not a fresh/bootstrap database. Aborting to avoid data overwrite.")
                    return False

        # Check existing rides
        if destination_counts.get("rides", 0) > 0:
            print(f"\nSAFETY ABORT: {destination_counts['rides']} rides already exist in destination database.")
            print("Aborting to avoid overwriting or mixing ride history.")
            return False

    print("Pre-flight destination checks:")
    print(f"  - Bootstrap Admin present: {'Yes (ID=' + str(bootstrap_admin_id) + ')' if bootstrap_admin_found else 'No (Fresh database)'}")
    print(f"  - Unexpected records      : None detected. Safe to proceed.")

    # 3. Perform Migration within a single Transaction
    print(f"\n[Step 3/5] Transferring records ({'Simulation' if dry_run else 'Executing within transaction'})...")

    try:
        with engine.begin() as tx_conn:
            # Table 1: accounts
            accounts = source_data.get("accounts", [])
            for acc in accounts:
                acc_dict = dict(acc)
                acc_id = acc_dict["id"]
                acc_email = acc_dict["email"]

                # If bootstrap admin exists and matches local admin
                if bootstrap_admin_found and (acc_id == bootstrap_admin_id or acc_dict.get("role") == "admin"):
                    # Update the existing bootstrap admin record with all original local data
                    update_cols = [k for k in acc_dict.keys() if k != "id"]
                    set_clause = ", ".join([f"{col} = :{col}" for col in update_cols])
                    stmt = text(f"UPDATE accounts SET {set_clause} WHERE id = :target_admin_id;")
                    params = dict(acc_dict)
                    params["target_admin_id"] = bootstrap_admin_id
                    tx_conn.execute(stmt, params)
                    print(f"  [accounts] Updated existing bootstrap admin record (ID={bootstrap_admin_id}, Email={acc_email})")
                else:
                    # Insert new account preserving ID
                    cols = list(acc_dict.keys())
                    col_names = ", ".join(cols)
                    placeholders = ", ".join([f":{c}" for c in cols])
                    stmt = text(f"INSERT INTO accounts ({col_names}) VALUES ({placeholders});")
                    tx_conn.execute(stmt, acc_dict)
                    print(f"  [accounts] Inserted ID={acc_id} ({acc_dict.get('role')}: {acc_dict.get('name')})")

            # Table 2: allowed_locations
            locations = source_data.get("allowed_locations", [])
            for loc in locations:
                loc_dict = dict(loc)
                # Check if location name already exists from bootstrap
                exists = tx_conn.execute(
                    text("SELECT id FROM allowed_locations WHERE name = :name;"),
                    {"name": loc_dict["name"]}
                ).fetchone()

                if exists:
                    # Update
                    update_cols = [k for k in loc_dict.keys() if k not in ("id", "name")]
                    set_clause = ", ".join([f"{c} = :{c}" for c in update_cols])
                    stmt = text(f"UPDATE allowed_locations SET {set_clause} WHERE name = :name;")
                    tx_conn.execute(stmt, loc_dict)
                else:
                    cols = list(loc_dict.keys())
                    stmt = text(f"INSERT INTO allowed_locations ({', '.join(cols)}) VALUES ({', '.join([':' + c for c in cols])});")
                    tx_conn.execute(stmt, loc_dict)

            print(f"  [allowed_locations] Transferred {len(locations)} pickup/drop locations.")

            # Table 3: rides
            # Note: 'drop' is quoted as \"drop\" for PostgreSQL safety
            rides = source_data.get("rides", [])
            for r in rides:
                r_dict = dict(r)
                cols = list(r_dict.keys())
                quoted_cols = [f'"{c}"' if c.lower() == "drop" else c for c in cols]
                stmt = text(f"INSERT INTO rides ({', '.join(quoted_cols)}) VALUES ({', '.join([':' + c for c in cols])});")
                tx_conn.execute(stmt, r_dict)
            print(f"  [rides] Transferred {len(rides)} rides.")

            # Table 4: otps
            otps = source_data.get("otps", [])
            for o in otps:
                o_dict = dict(o)
                cols = list(o_dict.keys())
                stmt = text(f"INSERT INTO otps ({', '.join(cols)}) VALUES ({', '.join([':' + c for c in cols])});")
                tx_conn.execute(stmt, o_dict)
            print(f"  [otps] Transferred {len(otps)} OTP records.")

            # Table 5: saved_places
            saved_places = source_data.get("saved_places", [])
            for sp in saved_places:
                sp_dict = dict(sp)
                cols = list(sp_dict.keys())
                stmt = text(f"INSERT INTO saved_places ({', '.join(cols)}) VALUES ({', '.join([':' + c for c in cols])});")
                tx_conn.execute(stmt, sp_dict)
            print(f"  [saved_places] Transferred {len(saved_places)} saved places.")

            # Table 6: feedback
            feedbacks = source_data.get("feedback", [])
            for fb in feedbacks:
                fb_dict = dict(fb)
                cols = list(fb_dict.keys())
                stmt = text(f"INSERT INTO feedback ({', '.join(cols)}) VALUES ({', '.join([':' + c for c in cols])});")
                tx_conn.execute(stmt, fb_dict)
            print(f"  [feedback] Transferred {len(feedbacks)} feedback records.")

            # Table 7: device_tokens
            tokens = source_data.get("device_tokens", [])
            for dt in tokens:
                dt_dict = dict(dt)
                cols = list(dt_dict.keys())
                stmt = text(f"INSERT INTO device_tokens ({', '.join(cols)}) VALUES ({', '.join([':' + c for c in cols])});")
                tx_conn.execute(stmt, dt_dict)
            print(f"  [device_tokens] Transferred {len(tokens)} device tokens.")

            # 4. Synchronize PostgreSQL Sequences
            if engine.dialect.name == "postgresql":
                print("\n[Step 4/5] Synchronizing PostgreSQL sequence generators...")
                for tbl in TABLE_ORDER:
                    try:
                        seq_query = text(f"""
                            SELECT setval(
                                pg_get_serial_sequence('{tbl}', 'id'),
                                COALESCE((SELECT MAX(id) FROM {tbl}), 1)
                            );
                        """)
                        tx_conn.execute(seq_query)
                        print(f"  Sequence for '{tbl}.id' synchronized.")
                    except Exception as seq_err:
                        print(f"  Sequence note for '{tbl}': {seq_err}")
            else:
                print(f"\n[Step 4/5] Target dialect is '{engine.dialect.name}'; skipping PostgreSQL sequence sync.")

            # 5. Post-migration Verification within Transaction
            print("\n[Step 5/5] Verifying post-migration record counts...")
            post_counts: Dict[str, int] = {}
            for tbl in TABLE_ORDER:
                cnt = tx_conn.execute(text(f"SELECT COUNT(*) FROM {tbl};")).scalar()
                post_counts[tbl] = cnt or 0
                expected = source_counts.get(tbl, 0)
                if post_counts[tbl] != expected:
                    raise ValueError(
                        f"Count verification mismatch for table '{tbl}': expected {expected}, found {post_counts[tbl]}"
                    )
                print(f"  - {tbl:<20}: Verified {post_counts[tbl]} == {expected} (OK)")

            if dry_run:
                print("\n[DRY RUN COMPLETED] All validations and simulation steps PASSED.")
                print("Rolling back transaction to keep destination database unchanged.")
                raise KeyboardInterrupt("DRY_RUN_ROLLBACK")

        # If not dry_run, the 'with engine.begin()' block commits automatically here
        print("\n" + "=" * 65)
        print("MIGRATION COMPLETED AND COMMITTED SUCCESSFULLY!")
        print("=" * 65)
        return True

    except KeyboardInterrupt as ki:
        if str(ki) == "DRY_RUN_ROLLBACK":
            print("\nTarget database remains completely unchanged (Dry-Run mode).")
            return True
        print("\nMigration interrupted. Transaction rolled back.")
        return False
    except Exception as e:
        print(f"\nERROR DURING MIGRATION: {e}")
        print("TRANSACTION ROLLED BACK. Target database remains in its previous state.")
        return False


def main():
    parser = argparse.ArgumentParser(description="Cabour SQLite to PostgreSQL Safe Migration Tool")
    parser.add_argument(
        "--sqlite-path",
        default=os.path.join(BASE_DIR, "instance", "cabapp.db"),
        help="Path to source SQLite database file"
    )
    parser.add_argument(
        "--target-url",
        default=os.environ.get("TARGET_DATABASE_URL") or os.environ.get("RENDER_DATABASE_URL") or os.environ.get("DATABASE_URL"),
        help="Target PostgreSQL connection URL (can also use TARGET_DATABASE_URL env var)"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Perform all checks and simulate transfer without committing"
    )

    args = parser.parse_args()

    success = run_migration(
        sqlite_path=args.sqlite_path,
        target_url=args.target_url,
        dry_run=args.dry_run
    )
    sys.exit(0 if success else 1)


if __name__ == "__main__":
    main()
