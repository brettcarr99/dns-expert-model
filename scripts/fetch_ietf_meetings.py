#!/usr/bin/env python3
"""Fetch IETF meeting materials and YouTube transcripts for DNS-related WGs.

Downloads minutes, agendas, slides text, and YouTube transcripts from the
IETF DataTracker API and caches them under meetings/{num}/{wg}/.

Usage:
    python3 scripts/fetch_ietf_meetings.py --since 90       # backfill IETF 90+
    python3 scripts/fetch_ietf_meetings.py --recent 3       # last 3 meetings
    python3 scripts/fetch_ietf_meetings.py --meeting 121    # specific meeting
"""

import argparse
import json
import os
import re
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

# Ensure user site-packages are in path (handles cases where the background
# shell resolves python3 to a different interpreter than the foreground one)
import site as _site
_user_site = _site.getusersitepackages() if hasattr(_site, 'getusersitepackages') else None
if _user_site and _user_site not in sys.path:
    sys.path.insert(0, _user_site)
# Also check the common macOS pip3 user install path explicitly
_mac_pip_path = str(Path.home() / 'Library/Python' / f'{sys.version_info.major}.{sys.version_info.minor}' / 'lib/python/site-packages')
if Path(_mac_pip_path).exists() and _mac_pip_path not in sys.path:
    sys.path.insert(0, _mac_pip_path)

try:
    from youtube_transcript_api import YouTubeTranscriptApi
    HAS_YT_API = True
except ImportError:
    HAS_YT_API = False
    print('[!] youtube-transcript-api not installed — transcripts will be skipped')
    print('    Install with: pip install youtube-transcript-api')

BASE_DIR     = Path('/Users/brettcarr/dns-experts')
MEETINGS_DIR = BASE_DIR / 'meetings'
API_BASE     = 'https://datatracker.ietf.org'

API_DELAY      = 0.4   # seconds between DataTracker API calls
DOWNLOAD_DELAY = 0.8   # seconds between material/transcript downloads

YOUTUBE_CUTOFF = 102   # IETF 90-101 have MP3 audio, not YouTube

DNS_WGS = ['dnsop', 'dnssd', 'add', 'deleg', 'dprive', 'dane']

MATERIAL_PREFIXES = ('minutes', 'agenda', 'slides')
# 'recording' handled separately — fetches YouTube transcript


# ── HTTP helpers ──────────────────────────────────────────────────────────────

def _get_json(path: str, params: str = '') -> dict:
    url = f"{API_BASE}{path}{'?' + params if params else ''}"
    req = urllib.request.Request(url, headers={'User-Agent': 'dns-expert-fetcher/1.0'})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode())


def _get_text(url: str) -> str:
    req = urllib.request.Request(url, headers={'User-Agent': 'dns-expert-fetcher/1.0'})
    with urllib.request.urlopen(req, timeout=30) as r:
        raw = r.read()
        return raw.decode('utf-8', errors='replace')


# ── Meeting API ───────────────────────────────────────────────────────────────

def get_ietf_meetings(limit: int = 300) -> list:
    """Return all concluded IETF plenary meetings ordered by number.

    Uses proceedings_final=True (covers IETF 97+). For IETF 90-96, the flag
    was never set even though those meetings are long concluded, so we
    include them by fetching their metadata directly.
    """
    # Fetch all proceedings_final=True meetings (IETF 97+)
    all_finalized = []
    offset = 0
    while True:
        data = _get_json('/api/v1/meeting/meeting/',
                         f'format=json&proceedings_final=True&limit=100&offset={offset}')
        objs = data.get('objects', [])
        all_finalized.extend(objs)
        total = data.get('meta', {}).get('total_count', 0)
        if len(all_finalized) >= total or len(objs) < 100:
            break
        offset += 100
        time.sleep(API_DELAY)

    # Keep only numeric meeting numbers
    ietf_only = [m for m in all_finalized if str(m.get('number', '')).isdigit()]

    # Supplement with IETF 90-96 (concluded but flag not set in DataTracker)
    existing_nums = {int(m['number']) for m in ietf_only}
    for num in range(90, 97):
        if num not in existing_nums:
            try:
                meta = get_meeting_meta(num)
                time.sleep(API_DELAY)
                if meta:
                    # Force flag to True — these are definitively concluded
                    meta['proceedings_final'] = True
                    ietf_only.append(meta)
            except Exception:
                pass

    ietf_only.sort(key=lambda m: int(m['number']))
    return ietf_only


def get_meeting_meta(num: int) -> dict:
    """Return metadata for a single meeting number."""
    data = _get_json('/api/v1/meeting/meeting/',
                     f'format=json&type=ietf&number={num}&limit=1')
    objs = data.get('objects', [])
    return objs[0] if objs else {}


def get_sessions(meeting_num: int, wg: str) -> list:
    """Return all sessions for a WG at a given meeting."""
    data = _get_json('/api/v1/meeting/session/',
                     f'format=json&group__acronym={wg}&meeting__number={meeting_num}&limit=20')
    return data.get('objects', [])


def get_document_meta(docname: str) -> dict:
    """Return DataTracker document metadata."""
    return _get_json(f'/api/v1/doc/document/{docname}/', 'format=json')


# ── Material download ─────────────────────────────────────────────────────────

def _doc_name_from_uri(uri: str) -> str:
    return uri.rstrip('/').split('/')[-1]


def _material_type(docname: str):
    """Return material type string or None."""
    for prefix in MATERIAL_PREFIXES:
        if docname.startswith(prefix + '-'):
            return prefix
    if docname.startswith('recording-'):
        return 'recording'
    return None


def _safe_stem(docname: str, material_type: str) -> str:
    """Turn a docname into a safe filename stem."""
    if material_type in ('minutes', 'agenda'):
        return material_type
    # slides-121-dnsop-chairs-slides-01 -> slides-chairs-slides
    # recording-121-dnsop-1 -> recording-1
    parts = docname.split('-')
    if material_type == 'slides':
        # Drop prefix 'slides', meeting num, wg acronym
        relevant = parts[3:]  # everything after slides-{num}-{wg}
        return 'slides-' + '-'.join(relevant) if relevant else 'slides'
    if material_type == 'recording':
        session_part = parts[-1]  # e.g. '1', '2'
        return f'recording-{session_part}'
    return docname


OLD_PROCEEDINGS_CUTOFF = 97   # IETF 90-96 use www.ietf.org/proceedings/ URL scheme


def _download_url_for_material(docname: str, meeting_num: int, rev_str: str) -> str:
    """Return the correct download URL depending on meeting era."""
    if meeting_num < OLD_PROCEEDINGS_CUTOFF:
        # Old scheme: www.ietf.org/proceedings/{num}/minutes/{docname}
        # or         www.ietf.org/proceedings/{num}/{docname}
        mtype = _material_type(docname)
        if mtype == 'minutes':
            return f'https://www.ietf.org/proceedings/{meeting_num}/minutes/{docname}'
        elif mtype == 'agenda':
            return f'https://www.ietf.org/proceedings/{meeting_num}/agenda/{docname}'
        else:
            # Slides from this era rarely render as text — skip gracefully
            return f'https://www.ietf.org/proceedings/{meeting_num}/{docname}'
    return f'{API_BASE}/meeting/{meeting_num}/materials/{docname}-{rev_str}'


def download_material(docname: str, meeting_num: int, wg: str,
                      dest_dir: Path, date: str) -> bool:
    """Download a text material from DataTracker. Returns True if newly saved."""
    mtype = _material_type(docname)
    if mtype not in MATERIAL_PREFIXES:
        return False

    stem = _safe_stem(docname, mtype)
    dest = dest_dir / f'{stem}.txt'
    if dest.exists():
        return False   # already cached

    try:
        meta = get_document_meta(docname)
        time.sleep(API_DELAY)
        rev = meta.get('rev', '00')
        try:
            rev_int = int(rev)
            rev_str = f'{rev_int:02d}'
        except (ValueError, TypeError):
            rev_str = str(rev).zfill(2)

        dl_url = _download_url_for_material(docname, meeting_num, rev_str)
        text = _get_text(dl_url)
        time.sleep(DOWNLOAD_DELAY)

        # Prepend metadata comment lines for the sync script
        header = f'# date: {date}\n# url: {dl_url}\n'
        dest.write_text(header + text, encoding='utf-8')
        return True

    except Exception as e:
        err = str(e)
        if '404' in err and meeting_num < OLD_PROCEEDINGS_CUTOFF:
            pass  # Old proceedings — agenda/slides may not exist at this URL, skip silently
        else:
            print(f'      ✗ {docname}: {e}')
        return False


# ── YouTube transcript download ───────────────────────────────────────────────

def _extract_video_id(url: str):
    """Extract YouTube video ID from URL, or None."""
    m = re.search(r'(?:v=|youtu\.be/|embed/)([A-Za-z0-9_-]{11})', url)
    return m.group(1) if m else None


def download_transcript(recording_docname: str, session_num: int,
                        meeting_num: int, dest_dir: Path, date: str) -> bool:
    """Download YouTube transcript for a recording. Returns True if newly saved."""
    dest = dest_dir / f'transcript-{session_num}.json'
    if dest.exists():
        return False

    if not HAS_YT_API:
        print(f'      ↷ {recording_docname}: youtube-transcript-api not installed')
        return False

    try:
        meta = get_document_meta(recording_docname)
        time.sleep(API_DELAY)
        youtube_url = meta.get('external_url', '')

        if not youtube_url or 'youtube.com' not in youtube_url and 'youtu.be' not in youtube_url:
            print(f'      ↷ {recording_docname}: no YouTube URL ({youtube_url[:60] if youtube_url else "empty"})')
            return False

        video_id = _extract_video_id(youtube_url)
        if not video_id:
            print(f'      ✗ Could not extract video ID from {youtube_url}')
            return False

        from youtube_transcript_api import YouTubeTranscriptApi  # noqa: F811
        api      = YouTubeTranscriptApi()
        snippets = api.fetch(video_id)
        data = {
            'youtube_url': youtube_url,
            'video_id':    video_id,
            'date':        date,
            'segments':    [{'text': s.text, 'start': s.start} for s in snippets],
        }
        dest.write_text(json.dumps(data, indent=2), encoding='utf-8')
        time.sleep(DOWNLOAD_DELAY)
        return True

    except Exception as e:
        err_str = str(e)
        if 'NoTranscriptFound' in err_str or 'TranscriptsDisabled' in err_str:
            print(f'      ↷ {recording_docname}: no transcript available')
        else:
            print(f'      ✗ {recording_docname}: {e}')
        return False


# ── Per-meeting fetch ─────────────────────────────────────────────────────────

def fetch_meeting(meeting_num: int, meeting_date: str) -> dict:
    """Fetch all DNS WG materials for a single meeting. Returns stats dict."""
    stats = {'new_txt': 0, 'new_transcripts': 0, 'skipped': 0, 'wgs_active': []}
    can_fetch_transcripts = meeting_num >= YOUTUBE_CUTOFF

    for wg in DNS_WGS:
        try:
            sessions = get_sessions(meeting_num, wg)
            time.sleep(API_DELAY)
        except Exception as e:
            print(f'    {wg}: session fetch failed — {e}')
            continue

        if not sessions:
            continue

        dest_dir = MEETINGS_DIR / str(meeting_num) / wg
        dest_dir.mkdir(parents=True, exist_ok=True)
        wg_new = 0
        recording_session_num = 0

        for session in sessions:
            materials = session.get('materials', [])
            for mat_uri in materials:
                docname = _doc_name_from_uri(mat_uri)
                mtype   = _material_type(docname)

                if mtype in MATERIAL_PREFIXES:
                    new = download_material(docname, meeting_num, wg, dest_dir, meeting_date)
                    if new:
                        wg_new += 1
                        stats['new_txt'] += 1
                        print(f'      + {docname}')
                    else:
                        stats['skipped'] += 1

                elif mtype == 'recording' and can_fetch_transcripts:
                    recording_session_num += 1
                    new = download_transcript(docname, recording_session_num,
                                              meeting_num, dest_dir, meeting_date)
                    if new:
                        stats['new_transcripts'] += 1
                        print(f'      + transcript-{recording_session_num} ({docname})')
                    else:
                        stats['skipped'] += 1

        if wg_new > 0:
            stats['wgs_active'].append(wg)

    return stats


# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description='Fetch IETF meeting materials for DNS WGs')
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--since',   type=int, metavar='NUM',
                       help='Fetch all meetings >= this number (e.g. --since 90)')
    group.add_argument('--recent',  type=int, metavar='N',
                       help='Fetch the N most recent concluded meetings')
    group.add_argument('--meeting', type=int, metavar='NUM',
                       help='Fetch a specific meeting number')
    args = parser.parse_args()

    MEETINGS_DIR.mkdir(parents=True, exist_ok=True)

    print('Fetching IETF meeting list...')
    all_meetings = get_ietf_meetings(limit=200)
    time.sleep(API_DELAY)

    # Filter to concluded meetings only (proceedings_final=True)
    concluded = [m for m in all_meetings if m.get('proceedings_final', False)]
    print(f'Found {len(concluded)} concluded IETF meetings '
          f'(latest: IETF {concluded[-1]["number"] if concluded else "?"})\n')

    # Select which meetings to process
    if args.meeting:
        targets = [m for m in concluded if int(m['number']) == args.meeting]
    elif args.since:
        targets = [m for m in concluded if int(m['number']) >= args.since]
    else:  # --recent
        targets = concluded[-args.recent:]

    if not targets:
        print('No matching concluded meetings found.')
        sys.exit(0)

    print(f'Processing {len(targets)} meeting(s): '
          f'IETF {targets[0]["number"]} – IETF {targets[-1]["number"]}\n')

    total_txt         = 0
    total_transcripts = 0
    new_meetings      = []

    for m in targets:
        num  = int(m['number'])
        date = m['date']
        city = m.get('city', '')
        print(f'── IETF {num}  ({date}, {city}) ────────────────────────────────')

        # Check if this meeting is already partially or fully fetched
        meeting_dir = MEETINGS_DIR / str(num)
        already_had = meeting_dir.exists()

        stats = fetch_meeting(num, date)
        total_txt         += stats['new_txt']
        total_transcripts += stats['new_transcripts']

        new_files = stats['new_txt'] + stats['new_transcripts']
        if not already_had and new_files > 0:
            new_meetings.append(num)
            print(f'  → NEW MEETING: {new_files} files  (WGs: {", ".join(stats["wgs_active"])})')
        elif new_files > 0:
            print(f'  → {new_files} new file(s)  (WGs: {", ".join(stats["wgs_active"])})')
        else:
            print(f'  → up to date')
        print()

    print('=' * 60)
    print(f'FETCH COMPLETE')
    print(f'  New text files:   {total_txt}')
    print(f'  New transcripts:  {total_transcripts}')
    if new_meetings:
        print(f'  NEW MEETINGS:     {new_meetings}')
    print('=' * 60)

    # Write summary for nightly email step
    summary = {
        'new_txt':        total_txt,
        'new_transcripts': total_transcripts,
        'new_meetings':   new_meetings,
    }
    Path('/tmp/dns_expert_meeting_fetch.log').write_text(json.dumps(summary))
    print(f'\n{total_txt} new text files, {total_transcripts} new transcripts')
    if new_meetings:
        for n in new_meetings:
            print(f'NEW IETF MEETING ADDED: IETF {n}')


if __name__ == '__main__':
    main()
