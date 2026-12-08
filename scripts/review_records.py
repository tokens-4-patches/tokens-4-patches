"""Index saved project findings and maintain reversible operator review decisions."""
import json
import re
import shutil
import sqlite3
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone

from collect_status import read_json
from repo_config import normalize, parse
from target_visibility import load as load_visibility
import model_config
import scan_config
from serve_status import project_activity
from run_status import progress as run_progress
from spend import total_project_spend


STATES = ('PENDING', 'CONFIRMED', 'EXPLOITED', 'REJECTED', 'DUPLICATE')
FIELDS = ('title', 'severity', 'confidence', 'category', 'cwe', 'language', 'created_at', 'updated_at')
DATE_ONLY = re.compile(r'^\d{4}-\d{2}-\d{2}$')


def report_timestamp(value, path):
    """Keep a date-only report header but borrow the file time for display.

    CodeCome writes ``created_at`` and ``updated_at`` as calendar dates. The
    dashboard shows the time too, so use the report file's modification time
    for the wall clock while preserving the recorded date. A full timestamp in
    the header always wins.
    """
    text = str(value or '').strip()
    if not DATE_ONLY.fullmatch(text):
        return text
    try:
        day = datetime.strptime(text, '%Y-%m-%d').date()
        modified = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).astimezone()
    except (OSError, ValueError):
        return text
    return modified.replace(year=day.year, month=day.month, day=day.day).isoformat(timespec='seconds')


def saved_findings(root):
    rows = []
    for meta in sorted((root / 'runs').glob('*/meta.json')):
        work = meta.parent
        if work.is_symlink() or meta.is_symlink() or work.name.startswith('.'):
            continue
        repo = read_json(meta).get('repo')
        try:
            repo = normalize(repo) if isinstance(repo, str) else None
        except ValueError:
            continue
        if not repo:
            continue
        for file in sorted((work / 'itemdb/findings').glob('*/CC-*.md')):
            match = re.fullmatch(r'(CC-\d+)-(.+)\.md', file.name)
            if (not match or file.parent.name not in STATES or file.resolve() != file
                    or not file.is_file()):
                continue
            with file.open('rb') as stream:
                raw = stream.read(256 * 1024 + 1)
                report = raw[:256 * 1024].decode('utf-8', errors='replace')
            sections = report.split('---', 2)
            header = sections[1] if len(sections) == 3 and not sections[0] else ''
            fields = {}
            for line in header.splitlines():
                name, _, value = line.partition(':')
                if name in (*FIELDS, 'id', 'status') and value.strip():
                    fields[name] = value.strip().strip('"\'')
            fields.setdefault('title', match[2].replace('-', ' '))
            fid = match[1]
            validation = re.search(r'^validation:[ \t]*\n((?:[ \t]+[^\n]*\n)+)', header, re.M)
            confirmed = fields.get('confidence', '').upper() == 'CONFIRMED' or bool(validation and re.search(
                r'''^\s+status:\s*["']?CONFIRMED["']?\s*$''', validation[1], re.I | re.M))
            evidence = work / 'itemdb/evidence' / fid
            recorded_status = fields.pop('status', '').upper()
            fields['verified'] = (len(raw) <= 256 * 1024 and fields.get('id', fid) == fid
                                  and recorded_status in ('CONFIRMED', 'EXPLOITED')
                                  and file.parent.name in ('CONFIRMED', 'EXPLOITED') and confirmed
                                  and evidence.resolve() == evidence and any(p.name != '.gitkeep' and p.is_file()
                                      and p.resolve() == p for p in evidence.rglob('*')))
            for heading, text in re.findall(r'^#{1,3} ([^\n]+)\n(.*?)(?=^#{1,3} |\Z)', report, re.M | re.S):
                if heading.strip().lower() in ('summary', 'remediation idea'):
                    fields[heading.strip().lower()] = text.strip()[:6000]
            for field in ('created_at', 'updated_at'):
                if field in fields:
                    fields[field] = report_timestamp(fields[field], file)
            rows.append(dict(fields, repo=repo, id=fid, state=file.parent.name.title()))
    return rows


def ledger(conn, table):
    if not conn.execute("SELECT 1 FROM sqlite_schema WHERE name=? AND type='table'", (table,)).fetchone():
        return {}
    entries = {}
    for key, raw in conn.execute(f'SELECT finding_key, data FROM {table}'):
        entry = json.loads(raw)
        if not isinstance(entry, dict):
            raise ValueError('Unreadable record')
        entries[key] = entry
    return entries


def inventory(root, db, jobs=None):
    rows = saved_findings(root)
    reviews, submissions, remote, patches = {}, {}, {}, {}
    if db.is_file():
        with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True)) as conn:
            conn.execute('PRAGMA trusted_schema=OFF')
            conn.execute('BEGIN')
            reviews, submissions, remote, patches = (ledger(conn, table) for table in
                                                     ('reviews', 'submissions', 'github_status', 'private_patches'))
    for row in rows:
        key = f"{row['repo']}#{row['id']}"
        entry = submissions.get(key, {})
        status = entry.get('status')
        row['review'] = status if status in ('submitted', 'in_flight', 'uncertain', 'blocked') else (
            'irrelevant' if key in reviews else
            'not_applicable' if row['state'] in ('Rejected', 'Duplicate') else 'open')
        if status == 'blocked':
            for field in ('blocked_reason', 'issue_url', 'policy_url', 'policy_path'):
                value = entry.get(field)
                if isinstance(value, str):
                    row[field] = value
        method = entry.get('method')
        if method in ('report', 'advisory'):
            row['method'] = method
        submitted = entry.get('at')
        if status == 'submitted' and isinstance(submitted, str):
            row['submitted_at'] = submitted
        ghsa = entry.get('ghsa_id')
        if isinstance(ghsa, str) and re.fullmatch(r'GHSA-[a-z0-9]{4}(?:-[a-z0-9]{4}){2}', ghsa):
            row['advisory'] = ghsa
            synced = remote.get(key, {})
            if synced.get('ghsa_id') == ghsa:
                row['github'] = synced.get('state')
                patch = patches.get(f"{row['repo']}#{ghsa}", {})
                if patch and patch.get('fork') == synced.get('private_fork'):
                    status = patch.get('status')
                    row['patch'] = status if isinstance(status, str) and status else patch.get('step')
                    step = patch.get('step')
                    if isinstance(step, str) and step:
                        row['patch_step'] = step
                    url = patch.get('url')
                    if isinstance(url, str) and re.fullmatch(r'https://github\.com/[\w.-]+/[\w.-]+/pull/[1-9]\d*', url):
                        row['pull'] = url
    config = root / 'config/repos.txt'
    pool = set(parse(config.read_text())) if config.exists() else set()
    visibility = load_visibility(config)
    try:
        overrides = scan_config.load(scan_config.default_path(config))['targets']
    except (OSError, ValueError):
        overrides = None
    counts = Counter(row['repo'] for row in rows)
    state = root / 'state'
    active, spend = project_activity(root / 'runs', state / 'opencode-v1/data/opencode/opencode.db', state, jobs or state)
    progress = run_progress(root / 'runs')
    projects = []
    for repo in sorted(pool | counts.keys() | visibility.keys() | active | (spend or {}).keys()):
        projects.append(dict(repo=repo, count=counts[repo], visibility=('Unlisted' if repo not in pool
                             else 'Public' if visibility.get(repo, True) else 'Private'), running=repo in active,
                             run=progress.get(repo), spend=None if spend is None else spend.get(repo),
                             autosubmit=None if overrides is None else not overrides.get(
                                 repo, {}).get('exclude_from_auto_submit', False),
                             model=model_config.load(model_config.patch_model_path(repo))))
    default_chain = model_config.load_chain(model_config.scan_model_path(root))
    try:
        usage = shutil.disk_usage(root)
        disk = {'used': usage.used, 'free': usage.free, 'total': usage.total}
    except OSError:
        disk = None
    return {'projects': projects, 'findings': rows, 'total_spend_usd': total_project_spend(spend),
            'default_model': default_chain[0] if default_chain else '', 'disk': disk}


def set_decision(root, db, repo, fid, decision):
    if decision not in ('open', 'irrelevant') or sum((r['repo'], r['id']) == (repo, fid) for r in saved_findings(root)) != 1:
        raise ValueError('Unknown or ambiguous finding or decision')
    key = f'{repo}#{fid}'
    db.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute('PRAGMA trusted_schema=OFF')
        conn.execute('BEGIN IMMEDIATE')
        if ledger(conn, 'submissions').get(key, {}).get('status') in ('submitted', 'in_flight', 'uncertain'):
            raise ValueError('The submission state prevents this change')
        conn.execute('CREATE TABLE IF NOT EXISTS reviews (finding_key TEXT PRIMARY KEY, data TEXT NOT NULL)')
        if decision == 'open':
            conn.execute('DELETE FROM reviews WHERE finding_key=?', (key,))
        else:
            data = json.dumps({'status': decision, 'at': datetime.now(timezone.utc).isoformat()})
            conn.execute('INSERT INTO reviews VALUES (?, ?) ON CONFLICT(finding_key) DO UPDATE SET data=excluded.data', (key, data))
