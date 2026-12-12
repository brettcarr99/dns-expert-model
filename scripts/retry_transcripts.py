#!/usr/bin/env python3
"""Retry downloading YouTube transcripts for meetings that don't have them yet.

Runs very slowly (30s between each) to avoid YouTube IP blocks.
Run this once manually after the initial backfill.

Usage:
    /usr/bin/python3 scripts/retry_transcripts.py [--since 102] [--delay 30]
"""
import argparse, json, sys, time
from pathlib import Path

BASE_DIR     = Path('/Users/brettcarr/dns-experts')
MEETINGS_DIR = BASE_DIR / 'meetings'

sys.path.insert(0, str(BASE_DIR))

# macOS pip3 user path
import sys as _sys
_mac = str(Path.home() / 'Library/Python/3.9/lib/python/site-packages')
if Path(_mac).exists() and _mac not in _sys.path:
    _sys.path.insert(0, _mac)

from scripts.fetch_ietf_meetings import download_transcript, get_sessions, get_document_meta, _doc_name_from_uri, API_DELAY

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--since', type=int, default=102)
    ap.add_argument('--delay', type=float, default=30.0,
                    help='Seconds between transcript downloads (default: 30)')
    args = ap.parse_args()

    print(f'Transcript retry — IETF {args.since}+, {args.delay}s between downloads\n')

    done = 0
    failed = 0

    for meeting_dir in sorted(MEETINGS_DIR.iterdir(), key=lambda p: int(p.name) if p.name.isdigit() else 0):
        if not meeting_dir.name.isdigit():
            continue
        num = int(meeting_dir.name)
        if num < args.since:
            continue

        for wg_dir in sorted(meeting_dir.iterdir()):
            if not wg_dir.is_dir():
                continue
            wg = wg_dir.name

            # Get sessions for this WG at this meeting
            try:
                sessions = get_sessions(num, wg)
                time.sleep(API_DELAY)
            except Exception:
                continue

            recording_session_num = 0
            for session in sessions:
                for mat_uri in session.get('materials', []):
                    docname = _doc_name_from_uri(mat_uri)
                    if not docname.startswith('recording-'):
                        continue
                    recording_session_num += 1
                    dest = wg_dir / f'transcript-{recording_session_num}.json'
                    if dest.exists():
                        continue

                    # Try to get meeting date from any existing txt file
                    date = ''
                    for f in wg_dir.glob('*.txt'):
                        for line in f.read_text(errors='replace').splitlines()[:2]:
                            if line.startswith('# date:'):
                                date = line.split(':', 1)[1].strip()
                                break
                        if date:
                            break

                    print(f'  IETF {num}/{wg}/transcript-{recording_session_num} ...')
                    ok = download_transcript(docname, recording_session_num, num, wg_dir, date)
                    if ok:
                        done += 1
                        print(f'    ✓ downloaded')
                    else:
                        failed += 1

                    print(f'    waiting {args.delay}s...')
                    time.sleep(args.delay)

    print(f'\nDone: {done} downloaded, {failed} failed/unavailable')

if __name__ == '__main__':
    main()
