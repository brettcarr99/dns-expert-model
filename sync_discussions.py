#!/usr/bin/env python3
"""Incremental mailing list discussion sync.

Indexes new discussion content (not yet in the DB) from the discussions/
directory tree, filtered to messages from Jan 2023 onwards.

Supported formats:
  - Individual .eml files  (ietf/dnsop, ietf/dd, ietf/dns-privacy)
  - Gzip'd mbox archives   (dns-oarc/dns-operations as .txt.gz,
                             ripe/dns-wg as .mbox.gz)

Usage:
    ~/dns-experts/.venv/bin/python ~/dns-experts/sync_discussions.py
    ~/dns-experts/.venv/bin/python ~/dns-experts/sync_discussions.py --dry-run
    ~/dns-experts/.venv/bin/python ~/dns-experts/sync_discussions.py --cutoff-year 2022
"""

import argparse
import gzip
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

# ── Path setup ─────────────────────────────────────────────────────────────────
BASE_DIR = Path('/Users/brettcarr/dns-experts')
sys.path.insert(0, str(BASE_DIR))

os.environ.setdefault('OLLAMA_HOST', 'http://127.0.0.1:11434')
if os.environ.get('OLLAMA_HOST', '').startswith('0.0.0.0'):
    os.environ['OLLAMA_HOST'] = 'http://127.0.0.1:11434'

from dns_expert.knowledge.db import KnowledgeDB
from dns_expert.knowledge.parsers.mail_parser import MailParser
from dns_expert.ollama_client import OllamaClient
from dns_expert.config import EMBED_MODEL, EMBEDDING_DIM

DISCUSSIONS_DIR = BASE_DIR / 'discussions'
DB_PATH         = BASE_DIR / 'dns_knowledge.db'
LOG_PATH        = Path('/tmp/dns_expert_disc_sync.log')

DEFAULT_CUTOFF_YEAR = 2023


# ── Date handling ──────────────────────────────────────────────────────────────

def parse_rfc2822_date(date_str: str):
    """Parse an RFC 2822 date string; returns a tz-aware datetime or None."""
    if not date_str:
        return None
    from email.utils import parsedate_to_datetime
    try:
        dt = parsedate_to_datetime(date_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


def is_recent_enough(date_str: str, cutoff: datetime) -> bool:
    """Return True if the message date is >= cutoff, or if the date is unparseable."""
    dt = parse_rfc2822_date(date_str)
    if dt is None:
        return True  # include rather than silently drop on bad dates
    return dt >= cutoff


# ── mbox.gz support (ripe/dns-wg uses .mbox.gz) ───────────────────────────────

def iter_mbox_gz(file_path: Path, list_name: str, mail_parser: MailParser):
    """Parse a .mbox.gz archive — same logic as MailParser.parse_gz_archive
    but accepts the .mbox.gz extension."""
    try:
        with gzip.open(file_path, 'rt', encoding='utf-8', errors='ignore') as f:
            content = f.read()
    except Exception as e:
        print(f'    ✗ Could not read {file_path.name}: {e}')
        return

    # Delegate to existing parser logic by temporarily pretending it's a .txt.gz
    # We pass the file_path so source_id paths are correct.
    yield from mail_parser.parse_gz_archive(file_path, list_name)


# ── Embed + insert helper ─────────────────────────────────────────────────────

EMBED_CHAR_LIMIT = 2000  # nomic-embed-text context window is 2048 tokens
EMBED_RETRIES    = 3


def _embed_and_insert(chunk: dict, client: OllamaClient,
                      db: KnowledgeDB, existing_ids: set) -> bool:
    """Embed a chunk (with truncation) and insert into DB. Returns True on success."""
    text = chunk['content'][:EMBED_CHAR_LIMIT]
    for attempt in range(1, EMBED_RETRIES + 1):
        try:
            chunk['embedding'] = client.get_embedding(text)
            db.insert_chunks_batch([chunk])
            existing_ids.add(chunk['source_id'])
            return True
        except Exception as e:
            if attempt < EMBED_RETRIES:
                wait = 2 ** attempt
                time.sleep(wait)
            else:
                return False
    return False


# ── Main sync logic ────────────────────────────────────────────────────────────

def sync_discussions(dry_run: bool = False, cutoff_year: int = DEFAULT_CUTOFF_YEAR):
    t0 = time.time()
    cutoff = datetime(cutoff_year, 1, 1, tzinfo=timezone.utc)

    print('=' * 70)
    print(f'DNS Expert — Incremental Discussion Sync  (cutoff: Jan {cutoff_year})')
    if dry_run:
        print('  *** DRY RUN — no DB writes ***')
    print('=' * 70)

    db = KnowledgeDB(DB_PATH, auto_unpack=False)
    client: OllamaClient | None = OllamaClient() if not dry_run else None

    if not dry_run:
        assert client is not None
        if not client.check_health():
            print('✗ Ollama is not reachable. Please start it.')
            sys.exit(1)
        print(f'✓ Ollama health check passed (embed model: {client.embed_model})\n')

    existing_ids = db.get_existing_source_ids(source_type='discussion')
    print(f'✓ DB opened — {len(existing_ids)} existing discussion source_ids\n')

    mail_parser = MailParser(DISCUSSIONS_DIR)
    # Narrow type for use inside loops (assert above already guarantees this)
    _client: OllamaClient = client  # type: ignore[assignment]

    total_new          = 0
    total_skipped_dup  = 0
    total_skipped_old  = 0
    total_failed       = 0
    list_counts        = {}

    # ── Walk the discussions directory ────────────────────────────────────────
    for org_dir in sorted(DISCUSSIONS_DIR.iterdir()):
        if not org_dir.is_dir():
            continue
        org_name = org_dir.name.lower()

        for list_dir in sorted(org_dir.iterdir()):
            if not list_dir.is_dir():
                continue
            list_name = f'{org_name}/{list_dir.name.lower()}'
            print(f'── {list_name} ────────────────────────────────────────────')

            new_this_list = 0
            dup_this_list = 0
            old_this_list = 0
            fail_this_list = 0

            # Collect all parseable files: .eml, .txt.gz, .mbox.gz
            eml_files  = sorted(list_dir.glob('*.eml'))
            gz_files   = sorted(list_dir.glob('*.txt.gz')) + sorted(list_dir.glob('*.mbox.gz'))

            # --- Process .eml files ---
            if eml_files:
                print(f'  .eml files: {len(eml_files)}')
            for eml_file in eml_files:
                chunks = mail_parser.parse_eml_file(eml_file, list_name)
                for chunk in chunks:
                    sid = chunk['source_id']
                    if sid in existing_ids:
                        dup_this_list += 1
                        continue
                    if not is_recent_enough(chunk.get('date', ''), cutoff):
                        old_this_list += 1
                        continue
                    if dry_run:
                        new_this_list += 1
                        existing_ids.add(sid)
                        continue
                    if _embed_and_insert(chunk, _client, db, existing_ids):
                        new_this_list += 1
                    else:
                        fail_this_list += 1
                        print(f'    ✗ Failed: {sid}')

            # --- Process .txt.gz / .mbox.gz archives ---
            if gz_files:
                print(f'  archive files: {len(gz_files)}')
            for gz_file in gz_files:
                chunks = mail_parser.parse_gz_archive(gz_file, list_name)
                for chunk in chunks:
                    sid = chunk['source_id']
                    if sid in existing_ids:
                        dup_this_list += 1
                        continue
                    if not is_recent_enough(chunk.get('date', ''), cutoff):
                        old_this_list += 1
                        continue
                    if dry_run:
                        new_this_list += 1
                        existing_ids.add(sid)
                        continue
                    if _embed_and_insert(chunk, _client, db, existing_ids):
                        new_this_list += 1
                    else:
                        fail_this_list += 1
                        print(f'    ✗ Failed: {sid}')

            total_new         += new_this_list
            total_skipped_dup += dup_this_list
            total_skipped_old += old_this_list
            total_failed      += fail_this_list
            list_counts[list_name] = new_this_list

            print(f'  → new: {new_this_list}  dup: {dup_this_list}  '
                  f'too old: {old_this_list}  failed: {fail_this_list}')

    elapsed = time.time() - t0

    # ── Summary ───────────────────────────────────────────────────────────────
    print()
    print('=' * 70)
    print('DISCUSSION SYNC COMPLETE' + (' (DRY RUN)' if dry_run else ''))
    print('=' * 70)
    print(f'  New messages indexed : {total_new}')
    print(f'  Already in DB (dup)  : {total_skipped_dup}')
    print(f'  Too old (pre-{cutoff_year})    : {total_skipped_old}')
    print(f'  Failed               : {total_failed}')
    print()
    print('  Per-list breakdown:')
    for lname, count in list_counts.items():
        print(f'    {lname}: {count} new')
    print()

    final_stats = db.get_stats()
    print(f'  DB discussion chunks : {final_stats.get("by_source", {}).get("discussion", "unknown")}')
    print(f'  DB total chunks      : {final_stats["total_chunks"]:,}')
    print(f'  Elapsed              : {elapsed:.1f}s ({elapsed / 60:.1f} min)')
    print('=' * 70)

    # Write log for nightly email step
    summary_line = f'{total_new} new messages indexed'
    LOG_PATH.write_text(
        f'DNS Expert Discussion Sync\n'
        f'Cutoff: Jan {cutoff_year}\n'
        f'New messages indexed: {total_new}\n'
        f'Already in DB: {total_skipped_dup}\n'
        f'Too old: {total_skipped_old}\n'
        f'Failed: {total_failed}\n'
        f'Elapsed: {elapsed:.1f}s\n'
        f'Per-list: {list_counts}\n'
    )
    print(f'\n✓ Log written to {LOG_PATH}')
    # This line is parsed by the nightly workflow step
    print(f'\n{summary_line}')


# ── Entry point ────────────────────────────────────────────────────────────────

if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='DNS Expert incremental discussion sync')
    parser.add_argument('--dry-run', action='store_true',
                        help='Count without embedding or writing to DB')
    parser.add_argument('--cutoff-year', type=int, default=DEFAULT_CUTOFF_YEAR,
                        help=f'Only index messages from Jan <year> onwards (default: {DEFAULT_CUTOFF_YEAR})')
    args = parser.parse_args()
    sync_discussions(dry_run=args.dry_run, cutoff_year=args.cutoff_year)
