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
import relations
import scan_config
from serve_status import project_activity
from run_status import progress as run_progress
from spend import total_project_spend


STATES = ('PENDING', 'CONFIRMED', 'EXPLOITED', 'REJECTED', 'DUPLICATE')
FIELDS = ('title', 'severity', 'confidence', 'category', 'cwe', 'language', 'created_at',
          'updated_at', 'suggested_owner', 'seam', 'cross_repo')
DATE_ONLY = re.compile(r'^\d{4}-\d{2}-\d{2}$')
SOURCE_REF = re.compile(r'(?<![\w/])(?P<path>[\w.+@-]+(?:/[\w.+@-]+)+):(?P<start>\d+)(?:-(?P<end>\d+))?')
SECTION_KEYS = {
    'summary': 'summary', 'remediation idea': 'remediation', 'affected code': 'affected_code',
    'counter-analysis': 'counter_analysis', 'validation result': 'validation_result',
    'data flow': 'data_flow', 'source-to-sink reasoning': 'source_to_sink', 'notes': 'notes',
    'cross-repo context': 'cross_repo_context', 'related repositories': 'related_context',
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
            elif name in ('files', 'cwe', 'related_repos'):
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
    if 'related_repos' in lists:
        fields['related_repos'] = [item for item in lists['related_repos'] if item]
    if 'cross_repo' in fields:
        fields['cross_repo'] = str(fields['cross_repo']).strip().lower() in ('true', 'yes', '1')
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


def source_target(value, repo, commit, related):
    """Return (repository, revision, repository-relative path) for a reference.

    ``context/<owner>/<name>/path`` points at a related checkout.  Everything
    else belongs to the audited repository and keeps the ``src/`` prefix rule.
    """
    path = str(value or '').strip()
    while path.startswith('./'):
        path = path[2:]
    path = path.lstrip('/')
    if path.startswith('context/'):
        parts = path.split('/', 3)
        if len(parts) == 4:
            related_repo = f'{parts[1]}/{parts[2]}'
            if related_repo in related:
                return related_repo, related[related_repo] or 'HEAD', parts[3]
    return repo, commit or 'HEAD', repository_path(path)


def source_links(repo, commit, files, sections, related=None):
    """Build GitHub links for the listed files and any file:line references."""
    related = related or {}
    refs = []
    for key in ('affected_code', 'data_flow', 'source_to_sink', 'cross_repo_context',
                'related_context'):
        for match in SOURCE_REF.finditer(sections.get(key, '')):
            value = match.group('path')
            target_repo, target_commit, path = source_target(value, repo, commit, related)
            if not path or path.startswith(('http:', 'https:')):
                continue
            # A context reference without a matching checkout cannot be linked
            # against the primary repository; drop it rather than mislead.
            if value.startswith('context/') and target_repo == repo:
                continue
            start = int(match.group('start'))
            end = int(match.group('end')) if match.group('end') else None
            refs.append((target_repo, target_commit, path, start, end))
    checkouts = []
    for value in files:
        target_repo, target_commit, path = source_target(value, repo, commit, related)
        if value.startswith('context/') and target_repo == repo:
            continue
        checkouts.append((target_repo, target_commit, path))
    result, seen = [], set()

    def add(target_repo, target_commit, path, start=None, end=None):
        if not path or (target_repo, path, start, end) in seen:
            return
        seen.add((target_repo, path, start, end))
        anchor = f'#L{start}' + (f'-L{end}' if end and end != start else '') if start else ''
        plain = '?plain=1' if path.lower().endswith(('.md', '.markdown')) else ''
        url = (f'https://github.com/{target_repo}/blob/{target_commit or "HEAD"}/'
               f'{quote(path, safe="/")}{plain}{anchor}')
        suffix = (f':{start}' + (f'-{end}' if end and end != start else '') if start else '')
        label = (f'{target_repo}:{path}' if target_repo != repo else path) + suffix
        result.append({'repo': target_repo, 'commit': target_commit or 'HEAD', 'path': path,
                       'line': start, 'end': end, 'label': label, 'url': url})

    for target_repo, target_commit, path in checkouts:
        hits = [ref for ref in refs
                if ref[0] == target_repo and (ref[2] == path or ref[2].endswith('/' + path)
                                              or path.endswith('/' + ref[2]))]
        if hits:
            for hit in hits:
                add(*hit)
        else:
            add(target_repo, target_commit, path)
    for ref in refs:
        add(*ref)
    return result[:20]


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
                           if key in ('summary', 'remediation', 'cross_repo_context',
                                      'related_context')})
            related, related_rows = {}, []
            context = read_json(work / 'context/index.json')
            context_items = context.get('repos') if isinstance(context, dict) else None
            for item in context_items if isinstance(context_items, list) else []:
                if not isinstance(item, dict) or not isinstance(item.get('repo'), str):
                    continue
                try:
                    context_repo = normalize(item['repo'])
                except ValueError:
                    continue
                context_commit = item.get('commit') if isinstance(item.get('commit'), str) else ''
                related[context_repo] = context_commit
                related_rows.append({
                    'repo': context_repo,
                    'commit': context_commit,
                    'kind': item.get('kind') if isinstance(item.get('kind'), str) else '',
                    'direction': item.get('direction') if isinstance(item.get('direction'), str) else '',
                    'validation': item.get('validation') if isinstance(item.get('validation'), str) else 'static',
                })
            for field in ('created_at', 'updated_at'):
                if field in fields:
                    fields[field] = report_timestamp(fields[field], file)
            related_repos = []
            raw_related = fields.get('related_repos', [])
            for value in raw_related if isinstance(raw_related, list) else []:
                try:
                    related_repos.append(normalize(value))
                except (AttributeError, ValueError):
                    continue
            if related_repos:
                fields['related_repos'] = related_repos
            else:
                fields.pop('related_repos', None)
            if 'suggested_owner' in fields:
                try:
                    fields['suggested_owner'] = normalize(fields['suggested_owner'])
                except (AttributeError, ValueError):
                    fields.pop('suggested_owner', None)
            sources = source_links(repo, commit, fields.get('files', []), body_sections, related)
            fields['cross_repo'] = bool(fields.get('cross_repo')) or bool(related_repos) \
                or any(source['repo'] != repo for source in sources)
            state = file.parent.name.title()
            row = dict(fields, repo=repo, id=fid, state=state,
                       work=work.name, report=file.relative_to(root).as_posix(),
                       commit=commit, run_model=run_model, related=related_rows,
                       sources=sources)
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
        default_effective = model_config.resolve_chain(default_chain, root=root, allow_empty=True)
    except (OSError, ValueError):
        default_effective = []
    try:
        usage = shutil.disk_usage(root)
        disk = {'used': usage.used, 'free': usage.free, 'total': usage.total}
    except OSError:
        disk = None
    relation_repos = sorted(pool | counts.keys() | visibility.keys())
    try:
        graph = relations.summary(relations.default_path(config), root, relation_repos)
    except (OSError, ValueError):
        graph = {}
    return {'projects': projects, 'findings': rows, 'total_spend_usd': total_project_spend(spend),
            'default_model': default_effective[0] if default_effective else '', 'disk': disk,
            'relations': graph}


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


def set_decisions(root, db, items, decision):
    """Apply one reversible decision to many findings in one transaction.

    Findings that already have a submitted or uncertain submission are skipped
    rather than aborting the batch, so the operator can select a mixed page and
    still dismiss everything that GitHub has not seen yet.
    """
    if decision not in ('open', 'irrelevant') or not isinstance(items, list) or not items:
        raise ValueError('Unknown or ambiguous finding or decision')
    pairs, seen = [], set()
    for item in items:
        if not isinstance(item, dict):
            raise ValueError('Unknown or ambiguous finding or decision')
        repo, fid = item.get('repo'), item.get('id')
        if not isinstance(repo, str) or not isinstance(fid, str):
            raise ValueError('Unknown or ambiguous finding or decision')
        pair = (repo, fid)
        if pair not in seen:
            seen.add(pair)
            pairs.append(pair)
    counts = Counter((r['repo'], r['id']) for r in saved_findings(root))
    updated, skipped = [], []
    for repo, fid in pairs:
        if counts[(repo, fid)] != 1:
            skipped.append({'repo': repo, 'id': fid, 'reason': 'unavailable'})
    valid = [pair for pair in pairs if counts[pair] == 1]
    db.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute('PRAGMA trusted_schema=OFF')
        conn.execute('BEGIN IMMEDIATE')
        submissions = ledger(conn, 'submissions')
        conn.execute('CREATE TABLE IF NOT EXISTS reviews (finding_key TEXT PRIMARY KEY, data TEXT NOT NULL)')
        at = datetime.now(timezone.utc).isoformat()
        for repo, fid in valid:
            key = f'{repo}#{fid}'
            if submissions.get(key, {}).get('status') in ('submitted', 'in_flight', 'uncertain'):
                skipped.append({'repo': repo, 'id': fid, 'reason': 'submitted'})
                continue
            if decision == 'open':
                conn.execute('DELETE FROM reviews WHERE finding_key=?', (key,))
            else:
                data = json.dumps({'status': decision, 'at': at})
                conn.execute('INSERT INTO reviews VALUES (?, ?) ON CONFLICT(finding_key) DO UPDATE SET data=excluded.data', (key, data))
            updated.append({'repo': repo, 'id': fid})
    return {'updated': updated, 'skipped': skipped}
