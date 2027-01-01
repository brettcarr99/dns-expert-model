#!/usr/bin/env python3
"""Incremental IETF meeting materials sync.

Indexes meeting materials (minutes/agenda/slides text files and YouTube
transcript JSON files) not yet in the knowledge DB.

Usage:
    .venv/bin/python sync_meetings.py
    .venv/bin/python sync_meetings.py --dry-run
    .venv/bin/python sync_meetings.py --since 110
"""

import argparse
import json
import os
import sys
import time
from pathlib import Path

BASE_DIR     = Path('/Users/brettcarr/dns-experts')
MEETINGS_DIR = BASE_DIR / 'meetings'
DB_PATH      = BASE_DIR / 'dns_knowledge.db'
LOG_PATH     = Path('/tmp/dns_expert_meeting_sync.log')

sys.path.insert(0, str(BASE_DIR))

os.environ.setdefault('OLLAMA_HOST', 'http://127.0.0.1:11434')
if os.environ.get('OLLAMA_HOST', '').startswith('0.0.0.0'):
    os.environ['OLLAMA_HOST'] = 'http://127.0.0.1:11434'

from dns_expert.knowledge.db import KnowledgeDB
from dns_expert.knowledge.parsers.meeting_parser import MeetingParser
from dns_expert.ollama_client import OllamaClient
from dns_expert.config import EMBED_MODEL

EMBED_CHAR_LIMIT = 2000
EMBED_RETRIES    = 3


def _embed_and_insert(chunk: dict, client: OllamaClient,
                      db: KnowledgeDB, existing_ids: set) -> bool:
    text = chunk['content'][:EMBED_CHAR_LIMIT]
    for attempt in range(1, EMBED_RETRIES + 1):
        try:
            chunk['embedding'] = client.get_embedding(text)
            db.insert_chunks_batch([chunk])
            existing_ids.add(chunk['source_id'])
            return True
        except Exception as e:
            if attempt < EMBED_RETRIES:
                time.sleep(2 ** attempt)
            else:
                return False
    return False


def _material_type(stem: str) -> str:
    if stem == 'minutes':
        return 'minutes'
    if stem == 'agenda':
        return 'agenda'
    if stem.startswith('slides'):
        return 'slides'
    return 'other'


def sync_meetings(dry_run: bool = False, since: int = 0):
    t0 = time.time()
    print('=' * 70)
    print('DNS Expert — Incremental Meeting Sync')
    if dry_run:
        print('  *** DRY RUN — no DB writes ***')
    print('=' * 70)

    db     = KnowledgeDB(DB_PATH, auto_unpack=False)
    client: OllamaClient | None = OllamaClient() if not dry_run else None

    if not dry_run:
        assert client is not None
        if not client.check_health():
            print('✗ Ollama not reachable.')
            sys.exit(1)
        print(f'✓ Ollama OK ({client.embed_model})\n')

    existing_ids = db.get_existing_source_ids(source_type='meeting')
    print(f'✓ DB opened — {len(existing_ids)} existing meeting source_ids\n')

    parser = MeetingParser()
    _client: OllamaClient = client  # type: ignore[assignment]

    total_new   = 0
    total_dup   = 0
    total_fail  = 0
    new_meetings: list[int] = []
    per_meeting: dict[int, int] = {}

    if not MEETINGS_DIR.exists():
        print('No meetings/ directory found — nothing to sync.')
        return

    for meeting_dir in sorted(MEETINGS_DIR.iterdir(), key=lambda p: int(p.name) if p.name.isdigit() else 0):
        if not meeting_dir.is_dir() or not meeting_dir.name.isdigit():
            continue
        num = int(meeting_dir.name)
        if since and num < since:
            continue

        meeting_new = 0

        for wg_dir in sorted(meeting_dir.iterdir()):
            if not wg_dir.is_dir():
                continue
            wg = wg_dir.name

            # ── Text materials (minutes, agenda, slides) ──────────────────────
            for txt_file in sorted(wg_dir.glob('*.txt')):
                mtype     = _material_type(txt_file.stem)
                source_id = f'meeting/{num}/{wg}/{txt_file.stem}'

                if any(sid.startswith(source_id + '-') for sid in existing_ids):
                    total_dup += 1
                    continue

                text = txt_file.read_text(errors='replace')
                # Read metadata from comment lines
                date = ''
                url  = ''
                for line in text.splitlines()[:3]:
                    if line.startswith('# date:'):
                        date = line.split(':', 1)[1].strip()
                    elif line.startswith('# url:'):
                        url = line.split(':', 1)[1].strip()

                if mtype == 'minutes':
                    chunks = parser.parse_minutes(text, num, wg, date, url)
                elif mtype == 'agenda':
                    chunks = parser.parse_agenda(text, num, wg, date, url)
                else:
                    chunks = parser.parse_slides(text, txt_file.stem, num, wg, date, url)

                for chunk in chunks:
                    if dry_run:
                        existing_ids.add(chunk['source_id'])
                        meeting_new += 1
                        total_new   += 1
                    elif _embed_and_insert(chunk, _client, db, existing_ids):
                        meeting_new += 1
                        total_new   += 1
                    else:
                        total_fail  += 1

            # ── Transcript JSON files ─────────────────────────────────────────
            for json_file in sorted(wg_dir.glob('transcript-*.json')):
                try:
                    session_num = int(json_file.stem.split('-')[1])
                except (IndexError, ValueError):
                    continue

                source_id_base = f'meeting/{num}/{wg}/transcript-{session_num}'
                if any(sid.startswith(source_id_base) for sid in existing_ids):
                    total_dup += 1
                    continue

                try:
                    data = json.loads(json_file.read_text())
                except Exception as e:
                    print(f'    ✗ Could not read {json_file}: {e}')
                    continue

                segments     = data.get('segments', [])
                youtube_url  = data.get('youtube_url', '')
                date         = data.get('date', '')

                if not segments:
                    continue

                chunks = parser.parse_transcript(segments, session_num, num, wg,
                                                 date, youtube_url)
                for chunk in chunks:
                    if dry_run:
                        existing_ids.add(chunk['source_id'])
                        meeting_new += 1
                        total_new   += 1
                    elif _embed_and_insert(chunk, _client, db, existing_ids):
                        meeting_new += 1
                        total_new   += 1
                    else:
                        total_fail  += 1

        if meeting_new > 0:
            per_meeting[num] = meeting_new
            print(f'  IETF {num}: +{meeting_new} chunks')

    elapsed = time.time() - t0
    print()
    print('=' * 70)
    print('MEETING SYNC COMPLETE' + (' (DRY RUN)' if dry_run else ''))
    print('=' * 70)
    print(f'  New chunks indexed : {total_new}')
    print(f'  Already in DB      : {total_dup}')
    print(f'  Failed             : {total_fail}')
    if new_meetings:
        for n in new_meetings:
            print(f'  NEW IETF MEETING ADDED: IETF {n}')
    print(f'  Elapsed            : {elapsed:.1f}s ({elapsed/60:.1f} min)')
    print('=' * 70)

    LOG_PATH.write_text(json.dumps({
        'new_chunks':   total_new,
        'failed':       total_fail,
        'new_meetings': new_meetings,
        'per_meeting':  {str(k): v for k, v in per_meeting.items()},
    }))
    print(f'\n✓ Log written to {LOG_PATH}')
    print(f'\n{total_new} new meeting chunks indexed')
    if new_meetings:
        for n in new_meetings:
            print(f'NEW IETF MEETING ADDED: IETF {n}')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='DNS Expert incremental meeting sync')
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--since', type=int, default=0,
                        help='Only process meetings >= this number')
    args = parser.parse_args()
    sync_meetings(dry_run=args.dry_run, since=args.since)
