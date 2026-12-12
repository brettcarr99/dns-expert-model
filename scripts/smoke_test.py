#!/usr/bin/env python3
"""End-to-end smoke test for the DNS Expert nightly release.

Tests:
  1. Unit tests (pytest) — parsers, search, CLI utils — no Ollama needed
  2. Release artifact — download latest dns_knowledge.dat, verify decrypt
  3. DB integrity — chunk counts reasonable, all source types present
  4. RAG query — real query through Ollama + search, verify non-empty response
  5. Update command — dns-expert update downloads and installs correctly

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
VENV_PY    = BASE_DIR / '.venv/bin/python'
VENV_PY3   = BASE_DIR / '.venv/bin/python3'
LOG_PATH   = Path('/tmp/dns_expert_smoke.log')
RELEASE_URL = 'https://github.com/brettcarr99/dns-expert-model/releases/latest/download/dns_knowledge.dat'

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


# ── 3. Release artifact download & decrypt ────────────────────────────────────
print('\n[3/6] Release artifact download & decrypt')
tmp_dat = Path(tempfile.mktemp(suffix='.dat'))
tmp_db  = Path(tempfile.mktemp(suffix='.db'))
try:
    t0 = time.time()
    urllib.request.urlretrieve(RELEASE_URL, tmp_dat)
    elapsed = time.time() - t0
    size_mb = tmp_dat.stat().st_size / (1024 * 1024)

    if tmp_dat.stat().st_size < 1024:
        record('release_download', False, f'File too small: {size_mb:.1f} MB — likely a 404 or redirect')
    else:
        record('release_download', True, f'{size_mb:.1f} MB in {elapsed:.1f}s')

    # Decrypt
    sys.path.insert(0, str(BASE_DIR))
    from dns_expert.knowledge.crypto import decrypt_file
    decrypt_file(tmp_dat, tmp_db)
    db_size_mb = tmp_db.stat().st_size / (1024 * 1024)
    record('release_decrypt', True, f'Decrypted to {db_size_mb:.1f} MB')

except Exception as e:
    record('release_download', False, traceback.format_exc())
    record('release_decrypt', False, 'Skipped — download failed')
    tmp_dat.unlink(missing_ok=True)
    tmp_db.unlink(missing_ok=True)


# ── 3. DB integrity ───────────────────────────────────────────────────────────
print('\n[4/6] DB integrity check')
try:
    from dns_expert.knowledge.db import KnowledgeDB
    db = KnowledgeDB(db_path=tmp_db)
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


# ── 4. RAG query (live Ollama) ────────────────────────────────────────────────
print('\n[5/6] RAG query test (live Ollama)')
try:
    ollama_env = {'OLLAMA_HOST': 'http://127.0.0.1:11434'}
    rc, out = run(
        [str(VENV_PY), '-m', 'dns_expert.cli', 'ask',
         'What port does DNS use and which RFC defines it?',
         '--db', str(tmp_db)],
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
print('\n[6/6] dns-expert update command')
try:
    rc, out = run(
        [str(VENV_PY), '-m', 'dns_expert.cli', 'update'],
        timeout=120,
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
