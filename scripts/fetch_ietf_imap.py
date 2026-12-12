#!/usr/bin/env python3
"""Download IETF mailing list messages via anonymous IMAP.

Fetches messages not already on disk since a given date and saves them
as .eml files in the discussions/ directory tree.

Usage:
    python3 fetch_ietf_imap.py [--since YYYY-MM-DD] [--lists dnsop,dd,dns-privacy]

Defaults:
    --since 2023-01-01
    --lists dnsop,dd,dns-privacy
"""
import argparse
import imaplib
import os
import ssl
import time
from datetime import datetime
from pathlib import Path

BASE_DIR = Path('/Users/brettcarr/dns-experts')
DISC_DIR = BASE_DIR / 'discussions' / 'ietf'

IMAP_HOST = 'imap.ietf.org'
IMAP_PORT = 993
IMAP_USER = 'anonymous'
IMAP_PASS = 'anonymous@dns-expert.local'

IMAP_FOLDER = {
    'dnsop':       'Shared Folders/dnsop',
    'dd':          'Shared Folders/dd',
    'dns-privacy': 'Shared Folders/dns-privacy',
}

FETCH_DELAY = 0.05   # seconds between individual fetches (polite pacing)
BATCH_SIZE  = 50     # UIDs to fetch in one IMAP FETCH command


def imap_date(dt: datetime) -> str:
    """Format datetime as IMAP SEARCH date: DD-Mon-YYYY."""
    return dt.strftime('%d-%b-%Y')


def connect() -> imaplib.IMAP4_SSL:
    ctx = ssl.create_default_context()
    m = imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT, ssl_context=ctx)
    m.login(IMAP_USER, IMAP_PASS)
    return m


def message_id_to_filename(raw_msg: bytes) -> str:
    """Extract Message-ID header value and turn it into a safe filename."""
    for line in raw_msg.split(b'\n'):
        if line.lower().startswith(b'message-id:'):
            mid = line.split(b':', 1)[1].strip().decode('ascii', errors='replace')
            mid = mid.strip('<>').replace('/', '_').replace(' ', '_')
            return mid[:200]  # cap filename length
    return None


def fetch_list(m: imaplib.IMAP4_SSL, list_name: str, since: datetime,
               dest_dir: Path) -> dict:
    folder = IMAP_FOLDER[list_name]
    dest_dir.mkdir(parents=True, exist_ok=True)

    # Build set of existing message IDs (filename stems)
    existing = {f.stem for f in dest_dir.glob('*.eml')}

    typ, cnt = m.select(f'"{folder}"', readonly=True)
    if typ != 'OK':
        return {'error': f'SELECT failed: {cnt}'}
    total = int(cnt[0]) if cnt and cnt[0] else 0

    # Search for messages since the cutoff date
    typ, uids_resp = m.uid('search', None, 'SINCE', imap_date(since))
    if typ != 'OK':
        return {'error': f'SEARCH failed: {uids_resp}'}

    all_uids = uids_resp[0].split() if uids_resp and uids_resp[0] else []
    print(f'  {list_name}: {total} total, {len(all_uids)} since {since.date()}')

    new_count  = 0
    skip_count = 0
    fail_count = 0

    # Fetch in batches
    for batch_start in range(0, len(all_uids), BATCH_SIZE):
        batch = all_uids[batch_start:batch_start + BATCH_SIZE]
        uid_set = b','.join(batch).decode()

        try:
            typ, data = m.uid('fetch', uid_set, '(RFC822)')
        except Exception as e:
            print(f'    batch fetch error: {e}')
            fail_count += len(batch)
            continue

        if typ != 'OK' or not data:
            fail_count += len(batch)
            continue

        # data is a flat list: [b'... {size}', b'<raw msg>', b')', ...]
        i = 0
        while i < len(data):
            item = data[i]
            if isinstance(item, tuple) and len(item) == 2:
                raw_msg = item[1]
                mid = message_id_to_filename(raw_msg)

                if mid and mid in existing:
                    skip_count += 1
                else:
                    fname = mid if mid else f'uid_{batch_start + i}'
                    path = dest_dir / f'{fname}.eml'
                    path.write_bytes(raw_msg)
                    if mid:
                        existing.add(mid)
                    new_count += 1
            i += 1

        if (batch_start // BATCH_SIZE + 1) % 5 == 0:
            print(f'    ... {batch_start + len(batch)}/{len(all_uids)}'
                  f'  new={new_count} skip={skip_count} fail={fail_count}')
        time.sleep(FETCH_DELAY)

    return {'new': new_count, 'skipped': skip_count, 'failed': fail_count,
            'total_searched': len(all_uids)}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--since', default='2023-01-01',
                        help='Fetch messages on or after this date (YYYY-MM-DD)')
    parser.add_argument('--lists', default='dnsop,dd,dns-privacy',
                        help='Comma-separated list names')
    args = parser.parse_args()

    since = datetime.strptime(args.since, '%Y-%m-%d')
    lists = [l.strip() for l in args.lists.split(',')]

    print(f'IETF IMAP fetch  since={since.date()}  lists={lists}')
    print('=' * 60)

    m = connect()
    print('Connected to imap.ietf.org (anonymous)\n')

    total_new = 0
    for lst in lists:
        dest = DISC_DIR / lst
        result = fetch_list(m, lst, since, dest)
        if 'error' in result:
            print(f'  ERROR: {result["error"]}')
        else:
            print(f'  → new={result["new"]}  skipped={result["skipped"]}'
                  f'  failed={result["failed"]}')
            total_new += result['new']
        print()

    m.logout()
    print('=' * 60)
    print(f'Done. Total new .eml files: {total_new}')


if __name__ == '__main__':
    main()
