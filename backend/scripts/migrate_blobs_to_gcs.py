"""
CLI utility to migrate legacy BYTEA blobs in PostgreSQL (media_files & compliance_records) to GCS.

Usage:
  python -m backend.scripts.migrate_blobs_to_gcs                  # dry-run (1 batch)
  python -m backend.scripts.migrate_blobs_to_gcs --execute --all  # execute all batches
"""
import argparse
import json
import os
import sys

# Ensure project root is on sys.path when executed directly
ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from backend.database.connection import SessionLocal
from backend.services.blob_migration_service import migrate_blobs_to_gcs


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Migrate legacy BYTEA blobs from PostgreSQL to Google Cloud Storage."
    )
    parser.add_argument(
        "--execute",
        action="store_true",
        help="Actually upload to GCS and null out DB BYTEA columns. Without this flag, runs dry-run.",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=25,
        help="Rows per table per batch (1-200, default: 25).",
    )
    parser.add_argument(
        "--only-media",
        action="store_true",
        help="Migrate only media_files.",
    )
    parser.add_argument(
        "--only-kyc",
        action="store_true",
        help="Migrate only compliance_records.",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="Loop batches until remaining == 0 or --max-batches is reached (only with --execute).",
    )
    parser.add_argument(
        "--max-batches",
        type=int,
        default=100,
        help="Safety cap when using --all (default: 100).",
    )
    args = parser.parse_args()

    if args.only_media and args.only_kyc:
        print(json.dumps({"error": "--only-media y --only-kyc son mutuamente excluyentes"}))
        return 1

    migrate_media = not args.only_kyc
    migrate_kyc = not args.only_media
    dry_run = not args.execute

    batches_run = 0
    results = []

    db = SessionLocal()
    try:
        max_iters = args.max_batches if (args.all and not dry_run) else 1
        while batches_run < max_iters:
            res = migrate_blobs_to_gcs(
                db,
                migrate_media=migrate_media,
                migrate_kyc=migrate_kyc,
                batch_size=args.batch_size,
                dry_run=dry_run,
            )
            results.append(res)
            batches_run += 1

            media_rem = res["media"]["remaining_in_db"] if migrate_media else 0
            kyc_rem = res["kyc"]["remaining_records_in_db"] if migrate_kyc else 0
            media_errs = len(res["media"]["errors"])
            kyc_errs = len(res["kyc"]["errors"])

            if dry_run or (media_rem == 0 and kyc_rem == 0) or (media_errs > 0 or kyc_errs > 0):
                break
    finally:
        db.close()

    output = {
        "batches_run": batches_run,
        "dry_run": dry_run,
        "results": results if len(results) > 1 else results[0],
    }
    print(json.dumps(output, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
