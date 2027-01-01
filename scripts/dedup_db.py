#!/usr/bin/env python3
"""One-off dedup and VACUUM for dns_knowledge.db.

Removes the duplicate rows caused by the sync_meetings.py source_id
check bug (exact-match vs startswith). Keeps the MIN(id) row per
source_id (first-inserted), then applies UNIQUE index and VACUUM.

Run once:
    python3 ~/dns-experts/scripts/dedup_db.py

Expected outcome: ~412k rows removed, DB shrinks from ~17 GB to ~1-2 GB.
Estimated runtime: 15-30 minutes (VACUUM on 17 GB SQLite is the slow part).
"""

import sqlite3
import time
from pathlib import Path

DB_PATH = Path('/Users/brettcarr/dns-experts/dns_knowledge.db')


def main():
    print(f'Opening {DB_PATH} …')
    con = sqlite3.connect(str(DB_PATH))
    con.execute("PRAGMA journal_mode=WAL;")
    con.execute("PRAGMA synchronous=NORMAL;")
    con.execute("PRAGMA cache_size=-128000;")  # 128 MB cache

    # Count before
    total_before = con.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
    unique_before = con.execute("SELECT COUNT(DISTINCT source_id) FROM documents").fetchone()[0]
    print(f'Before: {total_before:,} rows, {unique_before:,} unique source_ids')
    print(f'Duplicates to remove: {total_before - unique_before:,}')
    print()

    # Step 1: Delete duplicate rows, keeping the MIN(id) per source_id.
    # The docs_ad trigger fires for each deleted row and updates the FTS index.
    # Run in a loop — some duplicates survive the first pass when SQLite's NOT IN
    # subquery result set is very large (observed with 400k+ rows).
    print('Step 1: Deleting duplicate rows (this triggers FTS updates — may take 10-20 min)…')
    t0 = time.time()
    pass_num = 0
    total_deleted = 0
    while True:
        pass_num += 1
        cur = con.execute("""
            DELETE FROM documents
            WHERE id NOT IN (
                SELECT MIN(id) FROM documents GROUP BY source_id
            );
        """)
        con.commit()
        deleted = cur.rowcount
        total_deleted += deleted
        remaining = con.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
        print(f'  Pass {pass_num}: deleted {deleted:,} rows  ({remaining:,} remaining)')
        if deleted == 0:
            break
    elapsed = time.time() - t0
    print(f'  Done in {elapsed:.0f}s — {total_deleted:,} total rows removed')

    total_after = con.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
    print(f'  Rows after delete: {total_after:,} (removed {total_before - total_after:,})')
    print()

    # Step 2: Add UNIQUE index (will succeed now that duplicates are gone)
    print('Step 2: Creating UNIQUE index on source_id…')
    try:
        con.execute("DROP INDEX IF EXISTS idx_docs_source_id_unique;")
        con.execute("CREATE UNIQUE INDEX idx_docs_source_id_unique ON documents (source_id);")
        con.commit()
        print('  UNIQUE index created.')
    except Exception as e:
        print(f'  WARNING: Could not create UNIQUE index: {e}')
    print()

    # Step 3: VACUUM to reclaim space (takes 5-15 min on 17 GB)
    print('Step 3: VACUUM (reclaims disk space — may take 10-15 min)…')
    t0 = time.time()
    con.execute("VACUUM;")
    elapsed = time.time() - t0
    print(f'  Done in {elapsed:.0f}s')
    print()

    con.close()

    # Report final size
    size_mb = DB_PATH.stat().st_size / (1024 * 1024)
    print(f'Final DB size: {size_mb:.0f} MB')
    print('Done! The DB is ready for tonight\'s nightly run.')


if __name__ == '__main__':
    main()
