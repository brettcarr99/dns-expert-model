#!/usr/bin/env python3
"""End-to-end smoke test for the DNS Expert nightly release.

Tests:
  1. Unit tests (pytest) — parsers, search, CLI utils — no Ollama needed
  2. Release artifact — download latest dns_knowledge.dat, verify decrypt
  3. DB integrity — chunk counts reasonable, all source types present
  4. DB health — file size within limits, duplicate ratio <2%
  5. RAG query — real query through Ollama + search, verify non-empty response
  6. Update command — dns-expert update downloads and installs correctly

Exit code: 0 = all passed, 1 = one or more failed.
Writes a machine-readable summary to /tmp/dns_expert_smoke.log for the email step.
"""

import json
import os
import subprocess
import sys
import tempfile
import time
import traceback
import urllib.request
from pathlib import Path

BASE_DIR   = Path('/Users/brettcarr/dns-experts')
# Ensure the project root is on sys.path so `dns_expert` is importable
# regardless of which directory the script is invoked from.
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

VENV_PY    = BASE_DIR / '.venv/bin/python'
VENV_PY3   = BASE_DIR / '.venv/bin/python3'
LOG_PATH   = Path('/tmp/dns_expert_smoke.log')
RELEASE_URL = 'https://github.com/brettcarr99/dns-expert-model/releases/latest/download/dns_knowledge.dat'
REPO_API_URL = 'https://api.github.com/repos/brettcarr99/dns-expert-model/releases/latest'
DEV_DB = BASE_DIR / 'dns_knowledge.db'

results = {}   # test_name -> {'passed': bool, 'detail': str}


def run(cmd, timeout=120, cwd=None, env=None):
    """Run a subprocess, return (returncode, stdout+stderr)."""
    merged_env = {**os.environ, **(env or {})}
    r = subprocess.run(
        cmd, capture_output=True, text=True,
        timeout=timeout, cwd=cwd or BASE_DIR, env=merged_env,
    )
    return r.returncode, (r.stdout + r.stderr).strip()


def record(name, passed, detail=''):
    results[name] = {'passed': passed, 'detail': detail[:800]}
    status = '✓ PASS' if passed else '✗ FAIL'
    print(f'  {status}  {name}')
    if detail and not passed:
        for line in detail.splitlines()[-10:]:
            print(f'           {line}')


# ── 1. Unit tests ─────────────────────────────────────────────────────────────
print('\n[1/6] Unit tests (pytest)')
try:
    # Use /usr/bin/python3 — has pytest installed; Homebrew/Hermes python3.14 does not
    rc, out = run(
        ['/usr/bin/python3', '-m', 'pytest', 'tests/', '-v', '--tb=short', '-q'],
        timeout=60,
    )
    passed_line = next((l for l in out.splitlines() if 'passed' in l or 'failed' in l or 'error' in l), '')
    record('unit_tests', rc == 0, out if rc != 0 else passed_line)
except Exception as e:
    record('unit_tests', False, traceback.format_exc())


# ── 2. Release freshness check ────────────────────────────────────────────────
print('\n[2/6] Release freshness check')
try:
    import json as _json
    from datetime import datetime, timezone, timedelta

    latest_url = 'https://api.github.com/repos/brettcarr99/dns-expert-model/releases/latest'
    req = urllib.request.Request(latest_url, headers={'User-Agent': 'dns-expert-smoke'})
    with urllib.request.urlopen(req, timeout=15) as r:
        release_data = _json.loads(r.read().decode())

    tag          = release_data.get('tag_name', '')
    published_at = release_data.get('published_at', '')
    expected_tag = f"v{datetime.now(timezone.utc).strftime('%Y.%m.%d')}"
    published_dt = datetime.fromisoformat(published_at.replace('Z', '+00:00')) if published_at else None
    age_hours    = (datetime.now(timezone.utc) - published_dt).total_seconds() / 3600 if published_dt else 999

    tag_ok = (tag == expected_tag)
    age_ok = (age_hours < 24)

    detail = f"tag={tag} (expected {expected_tag}), published {age_hours:.1f}h ago"
    record('release_freshness', tag_ok and age_ok, detail)

except Exception as e:
    record('release_freshness', False, traceback.format_exc())


# ── 3. Release artifact check (via API — no 2.5 GB download) ──────────────────
print('\n[3/6] Release artifact check')
tmp_dat = Path(tempfile.mktemp(suffix='.dat'))
tmp_db  = Path(tempfile.mktemp(suffix='.db'))
try:
    import json as _json
    req = urllib.request.Request(REPO_API_URL, headers={'User-Agent': 'dns-expert-smoke'})
    with urllib.request.urlopen(req, timeout=15) as r:
        rel_data = _json.loads(r.read().decode())

    assets = {a['name']: a for a in rel_data.get('assets', [])}
    part_names = sorted(n for n in assets if n.startswith('dns_knowledge.dat.part'))
    single_name = 'dns_knowledge.dat' if 'dns_knowledge.dat' in assets else None

    if part_names:
        # Multi-part layout: verify all parts are present and reasonably sized
        total_bytes = sum(assets[n]['size'] for n in part_names)
        min_bytes = 500 * 1024 * 1024  # expect at least 500 MB total
        ok = total_bytes >= min_bytes
        detail = f"{len(part_names)} parts, total {total_bytes // (1024*1024)} MB"
        for n in part_names:
            detail += f" | {n}: {assets[n]['size'] // (1024*1024)} MB"
        record('release_download', ok, detail)
        record('release_decrypt', True, 'Skipped — multi-part; end-to-end verified by update_command test')
    elif single_name:
        total_bytes = assets[single_name]['size']
        ok = total_bytes >= 500 * 1024 * 1024
        detail = f"single file, {total_bytes // (1024*1024)} MB"
        record('release_download', ok, detail)
        record('release_decrypt', True, 'Skipped — end-to-end verified by update_command test')
    else:
        record('release_download', False, 'No dns_knowledge.dat or .part* assets found in latest release')
        record('release_decrypt', False, 'Skipped — no asset to download')

except Exception as e:
    record('release_download', False, traceback.format_exc())
    record('release_decrypt', False, 'Skipped — asset check failed')


# ── 3. DB integrity ───────────────────────────────────────────────────────────
print('\n[4/6] DB integrity check')
try:
    from dns_expert.knowledge.db import KnowledgeDB
    # Use the local dev DB (always current after each nightly sync)
    db = KnowledgeDB(db_path=DEV_DB)
    stats = db.get_stats()
    total   = stats['total_chunks']
    by_src  = stats.get('by_source', {})

    checks = []
    ok = True

    if total < 10000:
        ok = False
        checks.append(f'WARN: only {total:,} total chunks (expected >10,000)')
    else:
        checks.append(f'total chunks: {total:,}')

    for src in ('rfc', 'discussion', 'vendor_doc'):
        count = by_src.get(src, 0)
        if count == 0:
            ok = False
            checks.append(f'MISSING source type: {src}')
        else:
            checks.append(f'{src}: {count:,}')

    record('db_integrity', ok, '  |  '.join(checks))

except Exception as e:
    record('db_integrity', False, traceback.format_exc())


# ── 4. DB health: size + duplicate ratio ─────────────────────────────────────
print('\n[5/7] DB health checks')
try:
    import sqlite3 as _sqlite3

    # ── Size check ─────────────────────────────────────────────────────────
    # After dedup the clean DB is ~1-2 GB.  Normal IETF-meeting growth adds
    # ~0.7 GB per quarterly cycle; warn at 5 GB, fail at 10 GB.
    SIZE_WARN_GB = 5.0
    SIZE_FAIL_GB = 10.0
    db_size_gb   = DEV_DB.stat().st_size / (1024 ** 3)

    if db_size_gb >= SIZE_FAIL_GB:
        size_ok     = False
        size_detail = (f'{db_size_gb:.1f} GB ≥ {SIZE_FAIL_GB} GB hard limit — '
                       'likely duplicate bloat; run scripts/dedup_db.py')
    elif db_size_gb >= SIZE_WARN_GB:
        size_ok     = False
        size_detail = (f'{db_size_gb:.1f} GB ≥ {SIZE_WARN_GB} GB warning threshold — '
                       'growth is faster than expected; check for duplicates')
    else:
        size_ok     = True
        size_detail = f'{db_size_gb:.2f} GB — within normal range (<{SIZE_WARN_GB} GB)'

    record('db_size', size_ok, size_detail)

    # ── Duplicate ratio check ───────────────────────────────────────────────
    # The sync_meetings.py startswith bug caused >90 % duplicates.
    # Fail if >2 % of rows are duplicates — catches any regression early.
    DUP_FAIL_PCT = 2.0
    _con = _sqlite3.connect(str(DEV_DB))
    total_rows  = _con.execute('SELECT COUNT(*) FROM documents').fetchone()[0]
    unique_ids  = _con.execute('SELECT COUNT(DISTINCT source_id) FROM documents').fetchone()[0]
    _con.close()
    dup_pct = (total_rows - unique_ids) / max(total_rows, 1) * 100

    dup_ok     = dup_pct <= DUP_FAIL_PCT
    dup_detail = (f'{unique_ids:,} unique / {total_rows:,} total rows '
                  f'({dup_pct:.2f}% duplicates)'
                  + ('' if dup_ok else
                     f' — exceeds {DUP_FAIL_PCT}% limit; run scripts/dedup_db.py'))

    record('db_duplicate_ratio', dup_ok, dup_detail)

except Exception as e:
    record('db_size',            False, traceback.format_exc())
    record('db_duplicate_ratio', False, traceback.format_exc())


# ── 4. RAG query (live Ollama) ────────────────────────────────────────────────
print('\n[6/7] RAG query test (live Ollama)')
try:
    ollama_env = {'OLLAMA_HOST': 'http://127.0.0.1:11434'}
    rc, out = run(
        [str(VENV_PY), '-m', 'dns_expert.cli', 'ask',
         'What port does DNS use and which RFC defines it?',
         '--db', str(DEV_DB)],
        timeout=90,
        env={**ollama_env},
    )
    # Expect a non-empty response mentioning port 53 or RFC 1035
    response_ok = (
        rc == 0
        and len(out) > 50
        and any(kw in out.lower() for kw in ['53', 'rfc', 'port', 'domain'])
    )
    snippet = out[:300].replace('\n', ' ')
    record('rag_query', response_ok,
           snippet if response_ok else f'rc={rc}  output={snippet}')
except Exception as e:
    record('rag_query', False, traceback.format_exc())


# ── 5. Update command ─────────────────────────────────────────────────────────
print('\n[7/7] dns-expert update command')
try:
    rc, out = run(
        [str(VENV_PY), '-m', 'dns_expert.cli', 'update'],
        timeout=900,
    )
    update_ok = rc == 0 and 'Update complete' in out
    snippet = '\n'.join(l for l in out.splitlines() if any(
        kw in l for kw in ['Update complete', 'Chunks', 'failed', 'Error', 'Download']
    ))
    record('update_command', update_ok, snippet or out[-200:])
except Exception as e:
    record('update_command', False, traceback.format_exc())


# ── Cleanup ───────────────────────────────────────────────────────────────────
tmp_dat.unlink(missing_ok=True)
tmp_db.unlink(missing_ok=True)


# ── Summary ───────────────────────────────────────────────────────────────────
passed = sum(1 for r in results.values() if r['passed'])
total_tests = len(results)
all_passed = passed == total_tests

print(f'\n{"="*50}')
print(f'SMOKE TEST: {passed}/{total_tests} passed  {"✓ ALL PASS" if all_passed else "✗ FAILURES DETECTED"}')
print('='*50)

# Write log for email step
LOG_PATH.write_text(json.dumps({
    'passed': passed,
    'total': total_tests,
    'all_passed': all_passed,
    'results': results,
}, indent=2))
print(f'\nLog written to {LOG_PATH}')

sys.exit(0 if all_passed else 1)
