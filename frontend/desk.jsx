import React, { useEffect, useState } from 'react';
import { createRoot } from 'react-dom/client';
import { ActionMenu, Accordion, Alert, BodyShort, Button, Dialog, Heading, Link, Pagination, ProgressBar, Select, Switch, TextField } from '@navikt/ds-react';
import { MenuElipsisVerticalIcon } from '@navikt/aksel-icons';
import { ExternalLink, Notice, PageIntro, Panel, Shell, SpendTotal, StatusTag, Timestamp, formatUsd } from './shared';
import { compareGridRows, FilterableGrid, gridDefaults } from './grid';
import { StageCards, stageNames } from './stages';
import { ModelCatalogProvider, ModelCatalogStatus, ModelPicker, ModelProviderStatus } from './models';

const findingsPage = location.pathname !== '/';
const title = findingsPage ? 'Findings' : 'Admin dashboard';
const storageKey = 't4p-admin-token';
const reviewNames = { open: 'Open', submitted: 'Submitted', uncertain: 'Uncertain', in_flight: 'In progress', blocked: 'Blocked', irrelevant: 'Irrelevant' };
const blockedNames = {
  private_vulnerability_reporting_disabled: 'Private vulnerability reporting is disabled. A detail-free enablement issue was opened so the owner can turn it on.',
  security_policy: 'The repository has a security policy. Follow it instead of opening a public issue.',
  no_public_reporting_channel: 'Private vulnerability reporting, issues and discussions are disabled, and no security policy was found.',
  public_notice_failed: 'Private vulnerability reporting is disabled and the detail-free enablement issue could not be opened.',
  private_vulnerability_reporting_changed: 'GitHub reporting settings changed while the submission was being checked. Preview it again.',
  lookup_failed: 'Private vulnerability reporting is disabled, and the reporting channel could not be checked.',
};
const idFor = row => findingsPage ? `${row.repo}#${row.id}` : row.repo;
const closedReviews = new Set(['submitted', 'irrelevant']);
const closedStates = new Set(['Rejected', 'Duplicate']);
const closedGithub = new Set(['published', 'closed']);
const closedPatches = new Set(['pull_request_merged', 'pull_request_closed', 'advisory_closed']);
const findingStates = { Pending: 'Pending', Confirmed: 'Confirmed', Exploited: 'Exploited', Rejected: 'Rejected', Duplicate: 'Duplicate' };
const activeFinding = row => !closedReviews.has(row.review) && !closedStates.has(row.state)
  && !closedGithub.has(row.github) && !closedPatches.has(row.patch);

function storedToken() {
  try {
    const saved = localStorage.getItem(storageKey);
    if (saved) return saved;
    // Carry a token over from the tab-scoped storage used by older bundles.
    const legacy = sessionStorage.getItem(storageKey);
    if (legacy) {
      localStorage.setItem(storageKey, legacy);
      sessionStorage.removeItem(storageKey);
      return legacy;
    }
  } catch {}
  try {return sessionStorage.getItem(storageKey) || '';} catch {return '';}
}

function rememberToken(value) {
  try {localStorage.setItem(storageKey, value);} catch {}
  try {sessionStorage.removeItem(storageKey);} catch {}
}

function forgetToken() {
  try {localStorage.removeItem(storageKey);} catch {}
  try {sessionStorage.removeItem(storageKey);} catch {}
}

function Submission({ item, request, change, busy }) {
  const [mode, setMode] = useState('report'), [preview, setPreview] = useState(null), [advisory, setAdvisory] = useState('');
  const [loading, setLoading] = useState(false), [error, setError] = useState('');
  const identity = {repo: item.repo, id: item.id};
  async function prepare() {
    setLoading(true); setError(''); setPreview(null);
    try {setPreview(await request('/api/submission/preview', {...identity, mode}));}
    catch (e) {setError(e.message);}
    finally {setLoading(false);}
  }
  if (['uncertain', 'in_flight'].includes(item.review)) {
    const reconcile = ghsa => change('/api/submission/reconcile', {...identity, advisory: ghsa}, 'Submission record updated.');
    return <section className="stack"><Heading level="4" size="small">Reconcile submission</Heading>
      <BodyShort>Check GitHub before changing this record. An unresolved submission cannot be sent again.</BodyShort>
      <div className="form-row"><TextField label="GitHub advisory ID" value={advisory} onChange={e => setAdvisory(e.target.value)}/>
        <Button disabled={busy || !advisory.trim()} onClick={() => reconcile(advisory.trim())}>Verified submitted</Button>
        <Button variant="secondary" disabled={busy} onClick={() => {if (confirm('Did you verify on GitHub that no report exists?')) reconcile('');}}>Verified not submitted</Button></div></section>;
  }
  if (!['open', 'blocked'].includes(item.review) || !item.verified) return null;
  return <section className="stack">{item.review === 'blocked' && <Alert variant="warning" size="small">
    <BodyShort>{blockedNames[item.blocked_reason] || 'GitHub would not accept a private report for this repository.'}</BodyShort>
    {(item.policy_url || item.issue_url) && <div className="form-row">
      {item.policy_url && <ExternalLink href={item.policy_url}>Repository security policy</ExternalLink>}
      {item.issue_url && <ExternalLink href={item.issue_url}>Enablement issue</ExternalLink>}
    </div>}
  </Alert>}
  <div className="form-row"><Select label="Submission type" disabled={busy || loading} value={mode} onChange={e => {setMode(e.target.value); setPreview(null);}}><option value="report">Private report</option><option value="advisory">Draft advisory</option></Select>
    <Button variant="secondary" loading={loading} disabled={busy} onClick={prepare}>Preview submission</Button></div>
    {error && <BodyShort role="alert">{error}</BodyShort>}
    {preview && <><Heading level="4" size="small">GitHub payload for {item.repo}</Heading><pre className="finding-content">{JSON.stringify(preview.payload, null, 2)}</pre>
      <div><Button disabled={busy} onClick={() => change('/api/submission/send', {...identity, mode, digest: preview.digest}, 'Submitted to GitHub.')}>{mode === 'report' ? 'Send private report' : 'Create draft advisory'}</Button></div></>}
  </section>;
}

function detailValue(key, value) {
  if (key === 'created_at' || key === 'updated_at') return <Timestamp value={value}/>;
  if (key === 'github' || key === 'patch') return <StatusTag value={value}/>;
  return value;
}

function FindingDetail({ item, change, busy, request }) {
  const fields = [['Severity', 'severity'], ['Confidence', 'confidence'], ['Category', 'category'], ['CWE', 'cwe'], ['Language', 'language'],
    ['Created', 'created_at'], ['Updated', 'updated_at'], ['GitHub', 'github'], ['Patch', 'patch']];
  const decision = item.review === 'open' ? 'irrelevant' : 'open';
  return <div className="detail-body">
    <Heading level="3" size="small">{item.id}: {item.title}</Heading>
    {['summary', 'remediation idea'].map(key => item[key] && <section key={key}><strong>{key === 'summary' ? 'Summary' : 'Remediation idea'}</strong><BodyShort className="report-text">{item[key]}</BodyShort></section>)}
    <dl className="record-fields">{fields.map(([label, key]) => item[key] && <div key={key}><dt>{label}</dt><dd>{detailValue(key, item[key])}</dd></div>)}</dl>
    {item.advisory && <ExternalLink href={`https://github.com/${item.repo}/security/advisories/${item.advisory}`}>{item.advisory}</ExternalLink>}
    {item.pull && <ExternalLink href={item.pull}>Open patch pull request</ExternalLink>}
    {['open', 'irrelevant'].includes(item.review) && <div><Button size="small" variant="secondary" disabled={busy} onClick={() => change('/api/review', {repo: item.repo, id: item.id, decision}, `${item.id}: ${reviewNames[decision]}`)}>{decision === 'open' ? 'Restore to open' : 'Mark irrelevant'}</Button></div>}
    <Submission item={item} change={change} busy={busy} request={request}/>
  </div>;
}

// Pick a provider, then one of its models (searched as you type) or type a model ID.
function ModelForm({ repo = null, saved, busy, change, inherited, endpoint = '/api/patch-model', label, description }) {
  const [value, setValue] = useState(saved || '');
  useEffect(() => {setValue(saved || '');}, [repo, saved]);
  label = label || (repo ? 'Project patch model' : 'Default patch model');
  async function save(event) {
    event.preventDefault();
    await change(endpoint, {repo, model: value.trim()}, `${label} saved.`);
  }
  return <form className="form-row" onSubmit={save}>
    <ModelPicker className="grow" label={label} value={value} onChange={setValue}
      description={description || (repo ? `Leave blank to inherit ${inherited || 'the worker default'}.` : 'Leave blank to use the worker environment or its built-in default.')}/>
    <Button type="submit" disabled={busy || value.trim() === (saved || '')}>Save model</Button></form>;
}

function ProjectSettings({ row, data, busy, change, close }) {
  const [failed, setFailed] = useState(false);
  return <Dialog open onOpenChange={open => {if (!open) close();}}>
    <Dialog.Popup width="large">
      <Dialog.Header><Dialog.Title>Overrides for {row.repo}</Dialog.Title></Dialog.Header>
      <Dialog.Body><div className="stack">
        <StageCards profile={data.stages} repo={row.repo} change={change} busy={busy}/>
        <ModelForm repo={row.repo} saved={row.model} inherited={data.default_model} busy={busy} change={async (...args) => {const ok = await change(...args); if (ok) close(); else setFailed(true); return ok;}}/>
        {failed && <BodyShort role="alert">Override not saved. Check the model ID and try again.</BodyShort>}
      </div></Dialog.Body>
      <Dialog.Footer><Dialog.CloseTrigger><Button variant="secondary">Close</Button></Dialog.CloseTrigger></Dialog.Footer>
    </Dialog.Popup>
  </Dialog>;
}

const runStateNames = {running: 'Running', done: 'Finished', failed: 'Failed', interrupted: 'Interrupted'};

function stageName(phase) {
  if (!phase) return 'Preparing workspace';
  const name = stageNames[Number(phase) - 1];
  return name ? `Phase ${phase}: ${name}` : 'Unknown stage';
}

const resumePoint = run => run?.phase ? stageName(run.phase) : 'the start of the run';

function Activity({ row, queued }) {
  const run = row.run;
  if (row.running) return <span className="cell-stack">
    <strong className="working"><span className="spinner" aria-hidden="true"/>{run ? stageName(run.phase) : 'Starting'}</strong>
    <small className="cell-meta">{run?.state === 'running' ? 'Running now' : 'Preparing workspace'}</small>
  </span>;
  if (queued) return 'Queued';
  if (run && ['failed', 'interrupted'].includes(run.state)) return <span className="cell-stack">
    <strong>{runStateNames[run.state]}</strong><small className="cell-meta">{stageName(run.phase)}</small>
  </span>;
  return 'Idle';
}

function RunDetails({ row, busy, change, close }) {
  const run = row.run;
  async function resume() {
    const start = resumePoint(run);
    if (window.confirm(`Resume ${row.repo} from ${start}? The scanner continues with the phases saved for this target.`)
        && await change('/api/resume', {repo: row.repo}, `${row.repo} queued to resume from ${start}.`)) close();
  }
  return <Dialog open onOpenChange={open => {if (!open) close();}}>
    <Dialog.Popup width="large">
      <Dialog.Header>
        <Dialog.Title>Run activity for {row.repo}</Dialog.Title>
        <Dialog.Description>{row.running ? 'This run is active now.' : 'This run is not currently active.'}</Dialog.Description>
      </Dialog.Header>
      <Dialog.Body><div className="stack">
        {run?.started_at && <BodyShort size="small" className="muted">Started <Timestamp value={run.started_at}/></BodyShort>}
        {run ? <>
          <dl className="record-fields">
            <div><dt>Stage</dt><dd>
              {run.state === 'running'
                ? <span className="working"><span className="spinner" aria-hidden="true" />{stageName(run.phase)}</span>
                : stageName(run.phase)}
            </dd></div>
            <div><dt>State</dt><dd>{runStateNames[run.state] || run.state}</dd></div>
            {run.ts && <div><dt>Updated</dt><dd><Timestamp value={run.ts}/></dd></div>}
          </dl>
          <Heading level="3" size="small">Stage history</Heading>
          <ol className="run-timeline">{run.history.map((event, index) => <li key={`${event.ts || ''}:${index}`}>
            <span>{stageName(event.phase)}</span>
            <small>{runStateNames[event.state] || event.state}{event.ts ? <> · <Timestamp value={event.ts}/></> : ''}</small>
          </li>)}</ol>
        </> : <BodyShort>No scan stage has been recorded for this target yet. Start it with Run now, or wait for the scanner.</BodyShort>}
      </div></Dialog.Body>
      <Dialog.Footer>
        <Dialog.CloseTrigger><Button variant="secondary">Close</Button></Dialog.CloseTrigger>
        {run?.state === 'interrupted' && <Button loading={busy} disabled={busy} onClick={resume}>
          {run.phase ? `Resume from phase ${run.phase}` : 'Resume interrupted run'}</Button>}
      </Dialog.Footer>
    </Dialog.Popup>
  </Dialog>;
}

function deletionSummary(repo, result) {
  const removed = result?.removed || {};
  const counts = [['records', 'record'], ['previews', 'preview'], ['patch_jobs', 'patch job']]
    .filter(([key]) => removed[key]).map(([key, noun]) => `${removed[key]} ${noun}${removed[key] === 1 ? '' : 's'}`);
  const parts = [...counts, ...(removed.workspace ? ['workspace'] : []), ...(removed.clone ? ['clone'] : [])];
  return `Deleted ${repo}: ${parts.length ? parts.join(', ') : 'nothing was left to delete'}.`;
}

function Records({ data, busy, change, request, message }) {
  const [query, setQuery] = useState(() => new URLSearchParams(location.search).get('project') || '');
  const [filter, setFilter] = useState('active');
  const [sortOrder, setSort] = useState([{columnId: findingsPage ? 'created_at' : 'repo', direction: findingsPage ? 'desc' : 'asc'}]);
  const [expanded, setExpanded] = useState([]);
  const [page, setPage] = useState(1);
  const [target, setTarget] = useState('');
  const [editing, setEditing] = useState(null);
  const [inspecting, setInspecting] = useState(null);
  const [deleting, setDeleting] = useState(null);
  const [deleteAttempt, setDeleteAttempt] = useState(false);
  const [deleteError, setDeleteError] = useState('');
  const edited = editing && data.projects.find(r => r.repo === editing && r.visibility !== 'Unlisted');
  const inspected = inspecting && data.projects.find(r => r.repo === inspecting);
  const removedRow = deleting && data.projects.find(r => r.repo === deleting);
  const serviceDown = ['offline', 'unavailable'].includes(data.stages?.service);
  useEffect(() => {if (deleting && deleteAttempt && message?.error) setDeleteError(message.text);}, [deleting, deleteAttempt, message]);
  function updatePool(repo, action) {
    return change('/api/targets', {repo, action}, action === 'add' ? 'Target is in the project pool.' : 'Target removed. Saved findings were kept.');
  }
  function resumeInterrupted(row) {
    const start = resumePoint(row.run);
    if (window.confirm(`Resume ${row.repo} from ${start}? The scanner continues with the phases saved for this target.`)) {
      change('/api/resume', {repo: row.repo}, `${row.repo} queued to resume from ${start}.`);
    }
  }
  function visibility(row) {
    const show = row.visibility === 'Private';
    if (!show || window.confirm(`List ${row.repo} on the public status page?`)) {
      change('/api/visibility', {repo: row.repo, public: show}, 'Project visibility saved.');
    }
  }
  function startDelete(repo) {
    setDeleteError(''); setDeleteAttempt(false); setDeleting(repo);
  }
  function closeDelete() {
    setDeleting(null); setDeleteError(''); setDeleteAttempt(false);
  }
  async function deleteTarget(repo) {
    setDeleteError(''); setDeleteAttempt(true);
    if (await change('/api/targets', {repo, action: 'delete'}, result => deletionSummary(repo, result))) closeDelete();
  }
  const columns = findingsPage ? [
    {id: 'title', header: 'Finding', isRowHeader: true, width: {defaultValue: 340, grow: 3}, bodyCell: r => <span className="cell-stack"><strong>{r.title}</strong><small>{r.id}</small></span>},
    {id: 'repo', header: 'Project', width: {defaultValue: 240, grow: 1}},
    {id: 'state', header: 'Status', width: {defaultValue: 128, autoResizeOnce: true, resizeMin: 96, resizeMax: 160}, bodyCell: r => <StatusTag value={r.state} label={findingStates[r.state] || r.state}/>},
    {id: 'review', header: 'Review', width: {defaultValue: 136, autoResizeOnce: true, resizeMin: 96, resizeMax: 170}, bodyCell: r => <StatusTag value={r.review} label={reviewNames[r.review] || r.review}/>},
    {id: 'created_at', header: 'Created', align: 'right', width: {defaultValue: 144, autoResizeOnce: true, resizeMin: 104, resizeMax: 184},
      bodyCell: r => r.created_at ? <Timestamp value={r.created_at} compact/> : 'Unknown'},
  ] : [
    {id: 'repo', header: 'Project', isRowHeader: true, width: {defaultValue: 280, grow: 1}, bodyCell: r => <Link href={'/findings.html?project=' + encodeURIComponent(r.repo)}>{r.repo}</Link>},
    {id: 'visibility', header: 'Public listing', width: {defaultValue: 190}, bodyCell: r => r.visibility === 'Unlisted' ? 'Removed'
      : <Switch className="visibility-switch" size="small" checked={r.visibility === 'Public'} disabled={busy} onChange={() => visibility(r)}>{r.visibility}</Switch>},
    {id: 'count', header: 'Findings', align: 'right', width: {defaultValue: 120}},
    {id: 'running', header: 'Activity', width: {defaultValue: 210}, bodyCell: r => <Activity row={r} queued={data.queued?.includes(r.repo)}/>},
    {id: 'spend', header: 'Est. spend', align: 'right', width: {defaultValue: 150}, bodyCell: r => Number.isFinite(r.spend) ? formatUsd(r.spend) : '—'},
    {id: 'actions', header: 'Actions', align: 'right', width: {defaultValue: 260}, bodyCell: r => {
      const removed = r.visibility === 'Unlisted';
      return <div className="table-actions target-actions">
        {removed ? <Button size="small" variant="secondary" disabled={busy} onClick={() => updatePool(r.repo, 'add')}>Restore target</Button>
          : <Button size="small" variant="secondary" disabled={busy || r.running || data.queued?.includes(r.repo) || serviceDown}
            onClick={() => {if (confirm(`Run ${r.repo} now with its saved phases? Each phase uses its saved model.`)) change('/api/run', {repo: r.repo}, `${r.repo} queued. The scanner service picks it up within about ten seconds.`);}}>Run now</Button>}
        <ActionMenu size="small">
          <ActionMenu.Trigger>
            <Button size="small" variant="tertiary" disabled={busy} data-disable-keyboard-nav="true"
              aria-label={`More actions for ${r.repo}`} icon={<MenuElipsisVerticalIcon aria-hidden/>}/>
          </ActionMenu.Trigger>
          <ActionMenu.Content align="end">
            {(r.run || r.running || data.queued?.includes(r.repo)) && <ActionMenu.Item onSelect={() => setInspecting(r.repo)}>Run details</ActionMenu.Item>}
            {removed ? <ActionMenu.Item variant="danger" onSelect={() => startDelete(r.repo)}>Delete permanently</ActionMenu.Item> : <>
              {r.run?.state === 'interrupted' && <ActionMenu.Item onSelect={() => resumeInterrupted(r)}>Resume interrupted run</ActionMenu.Item>}
              <ActionMenu.Item onSelect={() => setEditing(r.repo)}>Overrides</ActionMenu.Item>
              <ActionMenu.Item variant="danger" onSelect={() => {if (confirm(`Remove ${r.repo} from the pool? Saved findings and settings will be kept.`)) updatePool(r.repo, 'remove');}}>Remove</ActionMenu.Item>
            </>}
          </ActionMenu.Content>
        </ActionMenu>
      </div>;
    }},
  ];
  const gridColumns = columns.map(c => ({bodyCell: r => r[c.id], isSortable: c.id !== 'actions', ...c}));
  const search = query.trim().toLowerCase();
  const statusMatches = r => filter === 'all'
    || (filter === 'active' ? activeFinding(r) : r.review === filter || r.state === filter);
  const rows = (findingsPage ? data.findings : data.projects).filter(r => statusMatches(r) && [r.repo, r.title, r.id].some(v => v?.toLowerCase().includes(search)))
    .sort((a, b) => compareGridRows(a, b, sortOrder, r => r, idFor));
  const pages = Math.max(1, Math.ceil(rows.length / 20));
  const current = Math.min(page, pages);
  const label = findingsPage ? 'Findings' : 'Projects';
  const detailsPanel = {expandedRowIds: expanded, onExpandedRowIdsChange: setExpanded, getContent: item => <FindingDetail key={idFor(item)} item={item} busy={busy} change={change} request={request}/>};
  return <Panel title={findingsPage ? `${rows.length} findings` : 'Project pool'} action={!findingsPage && <SpendTotal amount={data.total_spend_usd}/>}>
    <FilterableGrid label={label} className={findingsPage ? undefined : 'project-grid'} query={query} onQueryChange={q => {setQuery(q); setPage(1);}} data={rows.slice((current - 1) * 20, current * 20)} columns={gridColumns}
      filters={findingsPage && <Select size="small" label="Status" hideLabel value={filter} onChange={e => {setFilter(e.target.value); setPage(1);}}>
        <option value="active">Active findings</option>
        <option value="all">All statuses</option>
        <optgroup label="Review">{Object.entries(reviewNames).map(([key, text]) => <option value={key} key={key}>{text}</option>)}</optgroup>
        <optgroup label="Finding state">{Object.entries(findingStates).map(([key, text]) => <option value={key} key={key}>{text}</option>)}</optgroup>
      </Select>}
      defaultSettings={gridDefaults(gridColumns)} getRowId={idFor} tableProps={{layout: 'fixed', sorting: {sortOrder, onSortOrderChange: value => {setSort(value); setPage(1);}}, ...(findingsPage && {detailsPanel}), emptyContent: `No matching ${label.toLowerCase()}.`}} />
    {pages > 1 && <Pagination className="findings-pagination" page={current} count={pages} onPageChange={setPage} srHeading={{tag: 'h2', text: 'Record pages'}} />}
    {!findingsPage && serviceDown && <BodyShort size="small" className="muted table-note">The scanner service is not running, so targets cannot be started from here. Start it with: systemctl --user start tokens-4-patches-scan.service</BodyShort>}
    {!findingsPage && <form className="form-row add-target" onSubmit={async e => {e.preventDefault(); if (await updatePool(target.trim(), 'add')) setTarget('');}}>
      <TextField className="grow" label="Add a target" placeholder="owner/repository" description="Enter a repository or GitHub URL. New targets start private; restored targets keep their visibility." value={target} onChange={e => setTarget(e.target.value)} required/>
      <Button type="submit" disabled={busy || !target.trim()}>Add target</Button></form>}
    {edited && <ProjectSettings row={edited} data={data} busy={busy} change={change} close={() => setEditing(null)}/>}
    {inspected && <RunDetails row={inspected} busy={busy} change={change} close={() => setInspecting(null)}/>}
    {removedRow && <Dialog open onOpenChange={open => {if (!open) closeDelete();}}>
      <Dialog.Popup>
        <Dialog.Header><Dialog.Title>Permanently delete {removedRow.repo}?</Dialog.Title></Dialog.Header>
        <Dialog.Body><div className="stack">
          <BodyShort>This cannot be undone. Removing a target keeps its records; deleting them erases the following from this host:</BodyShort>
          <ul className="delete-list">
            <li>{removedRow.count ? `${removedRow.count} saved findings and their review and submission records` : 'Saved findings and their review and submission records'}</li>
            <li>The scan workspace (source snapshot, evidence, report) and the target clone</li>
            <li>Scan overrides, public visibility and the patch model override</li>
            <li>Submission previews and saved patch jobs</li>
          </ul>
          <BodyShort>Reports already sent to GitHub are not affected.</BodyShort>
          {deleteError && <BodyShort role="alert">{deleteError}</BodyShort>}
        </div></Dialog.Body>
        <Dialog.Footer>
          <Button variant="danger" disabled={busy} onClick={() => deleteTarget(removedRow.repo)}>Delete permanently</Button>
          <Dialog.CloseTrigger><Button variant="secondary">Cancel</Button></Dialog.CloseTrigger>
        </Dialog.Footer>
      </Dialog.Popup>
    </Dialog>}
  </Panel>;
}

const rateNames = {core: 'REST core', search: 'Search', code_search: 'Code search', graphql: 'GraphQL'};
const rateOrder = ['core', 'search', 'code_search', 'graphql'];

function rateRow(name, item) {
  const limit = Number(item?.limit) || 0;
  const used = Number.isFinite(item?.used) ? item.used : Math.max(0, limit - (Number(item?.remaining) || 0));
  const remaining = Number.isFinite(item?.remaining) ? item.remaining : Math.max(0, limit - used);
  const percent = limit ? Math.min(100, (used / limit) * 100) : 0;
  const tone = percent >= 90 ? 'danger' : percent >= 70 ? 'warning' : 'info';
  const period = item?.period_seconds === 60 ? 'minute' : 'hour';
  return <div className="github-rate-limit" key={name}>
    <div className="rate-limit-heading">
      <strong>{rateNames[name] || name}</strong>
      <span>{used.toLocaleString()} / {limit.toLocaleString()} used this {period}</span>
    </div>
    <ProgressBar size="small" value={used} valueMax={limit} data-color={tone} aria-label={`${rateNames[name] || name} rate limit`}/>
    <BodyShort size="small" className="muted">
      {remaining.toLocaleString()} remaining{item?.reset ? <> · resets <Timestamp value={item.reset * 1000}/></> : null}
    </BodyShort>
  </div>;
}

function GithubRateLimit({ data }) {
  const resources = data?.resources && typeof data.resources === 'object' ? data.resources : {};
  const names = rateOrder.filter(name => resources[name]);
  if (!names.length) {
    return <Panel title="GitHub API rate limit" description="Live values appear after the worker makes a GitHub request.">
      <BodyShort size="small" className="muted">{data?.source === 'unavailable' ? 'No rate-limit data yet. Save a GitHub token and let the worker make one request.' : 'No rate-limit data recorded yet.'}</BodyShort>
    </Panel>;
  }
  const live = data.source === 'live';
  return <Panel title="GitHub API rate limit" description={live ? 'Current values reported by GitHub. Response headers win when they disagree.' : 'Estimated from this worker’s own requests until GitHub can be reached.'}>
    <div className="rate-limit-list">{names.map(name => rateRow(name, resources[name]))}</div>
    {data.error && <BodyShort size="small" role="status">{data.error}</BodyShort>}
  </Panel>;
}

function GithubSettings({ saved, preview, change, busy }) {
  const [value, setValue] = useState('');
  async function save(event) {
    event.preventDefault();
    if (await change('/api/github-token', {token: value.trim()}, 'GitHub token saved.')) setValue('');
  }
  return <Panel title="GitHub access" description={saved ? `Saved token: ${preview}. Used by the patch worker.` : 'Save a token for the patch worker to access private advisories.'}>
    <form className="form-row" onSubmit={save}><TextField type="password" autoComplete="new-password" label={saved ? 'Replacement GitHub token' : 'GitHub token'} value={value} onChange={e => setValue(e.target.value)} />
      <Button disabled={busy || !value.trim()} type="submit">Save token</Button>
      {saved && <Button type="button" variant="tertiary" disabled={busy} onClick={() => {if (confirm('Remove the saved GitHub token?')) change('/api/github-token', {token: null}, 'GitHub token removed.');}}>Remove token</Button>}
    </form>
  </Panel>;
}

function Desk() {
  const [password, setPassword] = useState('');
  const [data, setData] = useState(null);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState(null);
  function lock() {
    forgetToken();
    setData(null); setMessage(null); setPassword('');
  }
  async function request(path, body, signal) {
    const response = await fetch(path, {cache: 'no-store', method: body ? 'POST' : 'GET', signal, headers: {'X-Admin-Token': storedToken(), 'Content-Type': 'application/json'}, body: body && JSON.stringify(body)});
    if (response.status === 401) {lock(); throw Error('Token rejected. Enter the admin token for this installation.');}
    if (!response.ok) throw Error(await response.text() || 'Request failed. Try refreshing.');
    return response.json();
  }
  async function refresh(path, body, success) {
    setBusy(true); setMessage(null);
    try {
      const result = path && await request(path, body);
      setData(await request('/api/inventory'));
      if (path === '/api/submission/send' && !['submitted', 'blocked'].includes(result.status)) throw Error(result.status === 'uncertain' ? 'Outcome unknown. Check GitHub before reconciling.' : `GitHub rejected the submission (HTTP ${result.code}).`);
      if (path === '/api/submission/send' && result.status === 'blocked') setMessage({text: blockedNames[result.reason] || 'Submission blocked. Check the finding for guidance.'});
      else if (success) setMessage({text: typeof success === 'function' ? success(result) : success});
      return true;
    } catch (error) {setMessage({error: true, text: error.message}); return false;}
    finally {setBusy(false);}
  }
  useEffect(() => {if (storedToken()) refresh();}, []);
  useEffect(() => {
    if (!data || busy || !(data.queued?.length || data.projects?.some(p => p.running))) return;
    const timer = setInterval(async () => {
      try {setData(await request('/api/inventory'));}
      catch (error) {setMessage({error: true, text: error.message});}
    }, 5000);
    return () => clearInterval(timer);
  }, [data, busy]);
  function unlock(event) {
    event.preventDefault(); rememberToken(password.trim()); setPassword(''); refresh();
  }
  return <Shell area={findingsPage ? 'findings' : 'admin'}>
    <PageIntro title={title} description={findingsPage ? 'Review saved findings, submissions and patch progress.' : 'Manage targets, visibility and access to private advisories.'}
      action={data && <div className="table-actions"><Button variant="secondary" loading={busy} onClick={() => refresh()}>Refresh</Button><Button variant="tertiary" disabled={busy} onClick={lock}>Lock</Button></div>}/>
    <Notice message={message}/>
    {!data ? <form className="stack sign-in" onSubmit={unlock}><TextField label="Admin token" type="password" autoComplete="current-password" value={password} onChange={e => setPassword(e.target.value)}/><div><Button loading={busy} disabled={!password || busy} type="submit">Unlock dashboard</Button></div></form>
      : <ModelCatalogProvider request={request}><Records data={data} change={refresh} request={request} busy={busy} message={message}/>{!findingsPage && <GithubRateLimit data={data.github_rate}/>}{!findingsPage && <Accordion className="settings-accordion">
        <Accordion.Item>
          <Accordion.Header>Settings</Accordion.Header>
          <Accordion.Content>
            <BodyShort className="muted settings-summary">Scanner stages, models, patch settings and GitHub access. Set once and leave.</BodyShort>
            <Panel title="Model providers" description="Provider keys stay in ~/.config/tokens-4-patches/.env, which only the scanner and the patch worker read. This dashboard never receives them."><ModelProviderStatus/></Panel>
            <Panel title="Scanner stages"><ModelCatalogStatus/><StageCards profile={data.stages} busy={busy} change={refresh}/>
              {data.stages && <div className="default-scan-model"><Heading level="3" size="small">Default scan model</Heading>
                <ModelForm saved={data.stages.base_saved} busy={busy} change={refresh} endpoint="/api/scan-model" label="Default scan model"
                  description={`Used by every phase that does not save a model of its own. Leave blank to use the built-in default: ${data.stages.base_default}.`}/></div>}</Panel>
            <Panel title="Patch settings"><ModelCatalogStatus/><ModelForm saved={data.default_model} busy={busy} change={refresh}/></Panel>
            <GithubSettings saved={data.github_token_saved} preview={data.github_token_preview} change={refresh} busy={busy}/>
          </Accordion.Content>
        </Accordion.Item>
      </Accordion>}</ModelCatalogProvider>}
  </Shell>;
}
createRoot(document.getElementById('root')).render(<Desk/>);
