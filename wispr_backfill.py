"""Run once to backfill past Wispr Flow notes into Attio (connecting at /wispr/connect already
backfills 14 days). Usage: python wispr_backfill.py 2026-12-01"""
import sys
from wispr_sync import sync

if __name__ == "__main__":
    since = sys.argv[1] if len(sys.argv) > 1 else "2026-12-01"
    print(f"Starting Wispr backfill since {since}...")
    posted, skipped = sync(since=since)
    print(f"\nBackfill complete: {posted} notes posted, {skipped} skipped.")
