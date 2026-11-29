"""Export enrolled physical visits from the local passage ledger to Supabase."""

import argparse
import logging
import os
from pathlib import Path
import sqlite3
import sys
from time import sleep

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.passage_store import PHYSICAL_INFERRED_TEST, PassageParkingStore
from app.supabase_parking import SupabaseParkingStore

log = logging.getLogger(__name__)


def sync_next_passage(store, cloud):
    event = store.next_cloud_passage()
    if event is None:
        return False
    cloud.sync_physical_passage(event, store)
    store.mark_cloud_passage_synced(event["id"])
    log.info("Uploaded physical %s event %s", event["camera"], event["id"])
    return True


def main():
    load_dotenv(ROOT / ".env")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, default=os.getenv("PARKING_DATABASE_PATH"))
    parser.add_argument("--photos", type=Path, default=os.getenv("PARKING_STORAGE_PATH"))
    parser.add_argument("--check", action="store_true", help="Verify the Supabase schema and bucket without uploading")
    args = parser.parse_args()

    cloud = SupabaseParkingStore()
    with cloud.client:
        if args.check:
            try:
                cloud.check_physical_passage_sync()
            except (OSError, ValueError) as exc:
                parser.exit(1, f"Supabase passage sync unavailable: {exc}. Verify the private bucket and migration 003.\n")
            print("Supabase passage sync schema and private bucket are ready.")
            return
        if os.getenv("PARKING_PASSAGE_CLOUD_SYNC", "false").lower() != "true":
            parser.error("Set PARKING_PASSAGE_CLOUD_SYNC=true to enable physical passage export")
        if args.database is None or not args.database.is_file() or args.photos is None or not args.photos.is_dir():
            parser.error("Select the existing physical ledger and photo archive with --database and --photos")

        store = PassageParkingStore(args.database, args.photos, PHYSICAL_INFERRED_TEST)
        checked = False
        retry_delay = 2
        while True:
            try:
                if not checked:
                    cloud.check_physical_passage_sync()
                    checked = True
                    log.info("Supabase passage archive is ready")
                if not sync_next_passage(store, cloud):
                    sleep(2)
                retry_delay = 2
            except (OSError, ValueError, KeyError, sqlite3.Error) as exc:
                log.warning("Upload pending (%s). Retrying in %d seconds.", exc, retry_delay)
                sleep(retry_delay)
                retry_delay = min(60, retry_delay * 2)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        main()
    except KeyboardInterrupt:
        pass
