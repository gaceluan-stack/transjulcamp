"""Daily logical backup of the Transjulcamp PostgreSQL database to Google Cloud Storage.

Runs as a Cloud Run Job (triggered daily by Cloud Scheduler):
    python -m backend.backup

Required environment variables:
    DATABASE_URL or SUPABASE_DB_URL  PostgreSQL connection string
    BACKUP_BUCKET                    GCS bucket name where backups are written
"""
import datetime
import gzip
import json
import os
import sys

import psycopg2

# Ordered so that parent tables come before the tables that reference them.
# restore.py relies on this order (inserts forward, deletes in reverse).
TABLES = [
    "roles",
    "users",
    "contacts",
    "drivers",
    "products",
    "machinery",
    "invoices",
    "work_guides",
    "schedules",
]

BACKUP_PREFIX = "backups/"


def get_db_url():
    url = os.getenv("DATABASE_URL") or os.getenv("SUPABASE_DB_URL")
    if not url:
        raise RuntimeError("DATABASE_URL / SUPABASE_DB_URL is not set.")
    return url


def dump_database(conn):
    cur = conn.cursor()
    snapshot = {
        "format_version": 1,
        "created_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "tables": {},
    }
    for table in TABLES:
        cur.execute(f"SELECT * FROM {table} ORDER BY 1")
        columns = [d[0] for d in cur.description]
        rows = [list(r) for r in cur.fetchall()]
        snapshot["tables"][table] = {"columns": columns, "rows": rows}
    cur.close()
    return snapshot


def run_backup():
    bucket_name = os.getenv("BACKUP_BUCKET")
    if not bucket_name:
        raise RuntimeError("BACKUP_BUCKET is not set.")

    # Fail loudly here: unlike the web app, a backup must never fall back to SQLite.
    conn = psycopg2.connect(get_db_url(), connect_timeout=15)
    try:
        snapshot = dump_database(conn)
    finally:
        conn.close()

    payload = gzip.compress(
        json.dumps(snapshot, default=str, ensure_ascii=False).encode("utf-8")
    )
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d-%H%M%S")
    blob_name = f"{BACKUP_PREFIX}transjulcamp-{stamp}.json.gz"

    from google.cloud import storage

    storage.Client().bucket(bucket_name).blob(blob_name).upload_from_string(
        payload, content_type="application/gzip"
    )

    counts = {t: len(snapshot["tables"][t]["rows"]) for t in TABLES}
    return {
        "blob_name": blob_name,
        "bucket": bucket_name,
        "bytes": len(payload),
        "counts": counts,
        "created_at": snapshot["created_at"],
    }


def main():
    result = run_backup()
    print(f"Backup OK -> gs://{result['bucket']}/{result['blob_name']} ({result['bytes']} bytes)")
    print(f"Row counts: {result['counts']}")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # non-zero exit makes Cloud Run mark the execution as failed
        print(f"BACKUP FAILED: {exc}", file=sys.stderr)
        sys.exit(1)
