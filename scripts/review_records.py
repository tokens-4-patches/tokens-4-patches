"""Index saved project findings and maintain reversible operator review decisions."""
import json
import re
import shutil
import sqlite3
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from urllib.parse import quote

from collect_status import read_json
from repo_config import normalize, parse
from target_visibility import load as load_visibility
import finding_discussion
import model_config
import scan_config
from serve_status import project_activity
from run_status import progress as run_progress
from spend import total_project_spend


STATES = ('PENDING', 'CONFIRMED', 'EXPLOITED', 'REJECTED', 'DUPLICATE')
FIELDS = ('title', 'severity', 'confidence', 'category', 'cwe', 'language', 'created_at', 'updated_at')
DATE_ONLY = re.compile(r'^\d{4}-\d{2}-\d{2}$')
SOURCE_REF = re.compile(r'(?<![\w/])(?P<path>[\w.+@-]+(?:/[\w.+@-]+)+):(?P<start>\d+)(?:-(?P<end>\d+))?')
SECTION_KEYS = {
    'summary': 'summary', 'remediation idea': 'remediation', 'affected code': 'affected_code',
    'counter-analysis': 'counter_analysis', 'validation result': 'validation_result',
    'data flow': 'data_flow', 'source-to-sink reasoning': 'source_to_sink', 'notes': 'notes',
}
PLACEHOLDER_TEXT = {'', 'pending.', 'todo.', 'tbd.', 'not applicable.'}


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


def frontmatter_fields(header):
    """Parse the flat display fields and the list fields we link to source."""
    fields, lists, current = {}, {}, None
    for line in header.splitlines():
        if not line or line.lstrip().startswith('#'):
            continue
        if line[:1] not in (' ', '\t'):
            name, _, value = line.partition(':')
            value = value.strip()
            current = None
            if name in (*FIELDS, 'id', 'status'):
                current = name
                if value:
                    fields[name] = value.strip('"\'')
            elif name in ('files', 'cwe'):
                current = name
                lists[name] = []
                if value.startswith('['):
                    lists[name] = [item.strip().strip('"\'') for item in value[1:-1].split(',') if item.strip()]
                elif value:
                    lists[name] = [value.strip('"\'')]
            continue
        if current in lists and line.strip().startswith('- '):
            lists[current].append(line.strip()[2:].strip().strip('"\''))
    if 'cwe' in lists:
        fields['cwe'] = ', '.join(item for item in lists['cwe'] if item)
    if 'files' in lists:
        fields['files'] = [item for item in lists['files'] if item]
    return fields


def repository_path(value):
    """Map a CodeCome workspace path back to its repository-relative path.

    CodeCome runs with the target checkout under ``src/``, so findings name
    ``src/pkg/file.go`` even though the repository path is ``pkg/file.go``.
    Strip exactly that snapshot prefix; a repository that really has a
    top-level ``src/`` appears as ``src/src/...`` here.
    """
    path = str(value or '').strip()
    while path.startswith('./'):
        path = path[2:]
    path = path.lstrip('/')
    return path[4:] if path.startswith('src/') else path


def meaningful_section(value):
    text = str(value or '').strip()
    return bool(text) and text.lower() not in PLACEHOLDER_TEXT and not text.lower().startswith(
        ('try to disprove the finding.', 'briefly describe the suspected vulnerability.'))


def source_links(repo, commit, files, sections):
    """Build GitHub links for the listed files and any file:line references."""
    refs = []
    for key in ('affected_code', 'data_flow', 'source_to_sink'):
        for match in SOURCE_REF.finditer(sections.get(key, '')):
            path = repository_path(match.group('path'))
            if not path or path.startswith(('http:', 'https:')):
                continue
            start = int(match.group('start'))
            end = int(match.group('end')) if match.group('end') else None
            refs.append((path, start, end))
    checkouts = [repository_path(path) for path in files]
    revision = commit or 'HEAD'
    result, seen = [], set()

    def add(path, start=None, end=None):
        path = repository_path(path)
        if not path or (path, start, end) in seen:
            return
        seen.add((path, start, end))
        anchor = f'#L{start}' + (f'-L{end}' if end and end != start else '') if start else ''
        plain = '?plain=1' if path.lower().endswith(('.md', '.markdown')) else ''
        url = f'https://github.com/{repo}/blob/{revision}/{quote(path, safe="/")}{plain}{anchor}'
        label = path + (f':{start}' + (f'-{end}' if end and end != start else '') if start else '')
        result.append({'path': path, 'line': start, 'end': end, 'label': label, 'url': url})

    for path in checkouts:
        hits = [ref for ref in refs if ref[0] == path or ref[0].endswith('/' + path) or path.endswith('/' + ref[0])]
        if hits:
            for hit in hits:
                add(*hit)
        else:
            add(path)
    for ref in refs:
        add(*ref)
    return result[:16]


def rejection_reason(sections):
    parts = []
    for label, key in (('Counter-analysis', 'counter_analysis'), ('Validation result', 'validation_result')):
        if meaningful_section(sections.get(key)):
            parts.append(f'**{label}**\n\n{sections[key]}')
    if not parts and meaningful_section(sections.get('notes')):
        parts.append(sections['notes'])
    return '\n\n'.join(parts)


def saved_findings(root):
    rows = []
    for meta in sorted((root / 'runs').glob('*/meta.json')):
        work = meta.parent
        if work.is_symlink() or meta.is_symlink() or work.name.startswith('.'):
            continue
        meta_data = read_json(meta)
        repo = meta_data.get('repo') if isinstance(meta_data, dict) else None
        try:
            repo = normalize(repo) if isinstance(repo, str) else None
        except ValueError:
            continue
        if not repo:
            continue
        models = meta_data.get('models') if isinstance(meta_data, dict) else None
        run_model = meta_data.get('model') if isinstance(meta_data, dict) else None
        if not isinstance(run_model, str) or not run_model:
            run_model = models[0] if isinstance(models, list) and models and isinstance(models[0], str) else ''
        commit = meta_data.get('commit') if isinstance(meta_data, dict) else None
        commit = commit if isinstance(commit, str) and re.fullmatch(r'[0-9a-f]{7,64}', commit) else ''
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
            fields = frontmatter_fields(header)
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
            body_sections = {}
            for heading, text in re.findall(r'^#{1,3} ([^\n]+)\n(.*?)(?=^#{1,3} |\Z)', report, re.M | re.S):
                key = SECTION_KEYS.get(heading.strip().lower())
                if key:
                    body_sections[key] = text.strip()[:6000]
            fields.update({key: value for key, value in body_sections.items()
                           if key in ('summary', 'remediation')})
            for field in ('created_at', 'updated_at'):
                if field in fields:
                    fields[field] = report_timestamp(fields[field], file)
            state = file.parent.name.title()
            row = dict(fields, repo=repo, id=fid, state=state,
                       work=work.name, report=file.relative_to(root).as_posix(),
                       commit=commit, run_model=run_model,
                       sources=source_links(repo, commit, fields.get('files', []), body_sections))
            if state in ('Rejected', 'Duplicate'):
                row['rejection_reason'] = rejection_reason(body_sections) or (
                    'CodeCome did not save a written rejection reason for this finding.')
            rows.append(row)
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
    finding_discussion.overlay_rows(root, rows)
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
