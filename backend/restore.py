"""Restore the Transjulcamp database from a backup produced by backend/backup.py.

WARNING: this REPLACES all current data in the target database.

Usage:
    python -m backend.restore <file.json.gz | gs://bucket/backups/file.json.gz> --yes

Uses DATABASE_URL or SUPABASE_DB_URL (from the environment or the local .env).
"""
import gzip
import json
import os
import sys

import psycopg2

from backend.backup import TABLES, get_db_url


def load_backup(source):
    if source.startswith("gs://"):
        from google.cloud import storage

        bucket_name, blob_name = source[5:].split("/", 1)
        raw = storage.Client().bucket(bucket_name).blob(blob_name).download_as_bytes()
    else:
        with open(source, "rb") as f:
            raw = f.read()
    return json.loads(gzip.decompress(raw).decode("utf-8"))


def restore(snapshot, conn):
    cur = conn.cursor()
    # Delete children first, then parents.
    for table in reversed(TABLES):
        cur.execute(f"DELETE FROM {table}")

    for table in TABLES:
        data = snapshot["tables"].get(table)
        if not data or not data["rows"]:
            continue
        cols = data["columns"]
        placeholders = ", ".join(["%s"] * len(cols))
        cur.executemany(
            f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({placeholders})",
            data["rows"],
        )

    # Realign SERIAL sequences with the restored IDs.
    for table in TABLES:
        cur.execute(
            f"SELECT setval(pg_get_serial_sequence('{table}', 'id'), "
            f"COALESCE((SELECT MAX(id) FROM {table}), 1), "
            f"(SELECT COUNT(*) > 0 FROM {table}))"
        )
    conn.commit()
    cur.close()


def main():
    args = [a for a in sys.argv[1:] if a != "--yes"]
    if len(args) != 1:
        print(__doc__)
        sys.exit(2)
    if "--yes" not in sys.argv:
        print("Refusing to restore without --yes (this replaces ALL current data).")
        sys.exit(2)

    snapshot = load_backup(args[0])
    conn = psycopg2.connect(get_db_url(), connect_timeout=15)
    try:
        restore(snapshot, conn)
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    counts = {t: len(snapshot["tables"].get(t, {}).get("rows", [])) for t in TABLES}
    print(f"Restore OK from backup created at {snapshot.get('created_at')}")
    print(f"Row counts: {counts}")


if __name__ == "__main__":
    # Allow running locally with credentials from .env
    if os.path.exists(".env") and not (os.getenv("DATABASE_URL") or os.getenv("SUPABASE_DB_URL")):
        import backend.database  # noqa: F401  (loads .env into the environment)
    main()
