import React, { useEffect, useState } from 'react';
import { createRoot } from 'react-dom/client';
import { BodyShort, Button, Heading, Link, Pagination, Select, TextField } from '@navikt/ds-react';
import { ExternalLink, Notice, PageIntro, Panel, Shell } from './shared';
import { compareGridRows, FilterableGrid, gridDefaults } from './grid';

const findingsPage = location.pathname !== '/';
const title = findingsPage ? 'Findings' : 'Admin dashboard';
const storageKey = 't4p-admin-token';
const reviewNames = { open: 'Open', submitted: 'Submitted', uncertain: 'Uncertain', in_flight: 'In progress', irrelevant: 'Irrelevant' };
const idFor = row => findingsPage ? `${row.repo}#${row.id}` : row.repo;

function FindingDetail({ item, change, busy }) {
  const fields = [['Severity', 'severity'], ['Confidence', 'confidence'], ['Category', 'category'], ['CWE', 'cwe'], ['Language', 'language'],
    ['Created', 'created_at'], ['Updated', 'updated_at'], ['GitHub', 'github'], ['Patch', 'patch']];
  const decision = item.review === 'open' ? 'irrelevant' : 'open';
  return <div className="detail-body">
    <Heading level="3" size="small">{item.id}: {item.title}</Heading>
    {['summary', 'remediation idea'].map(key => item[key] && <section key={key}><strong>{key === 'summary' ? 'Summary' : 'Remediation idea'}</strong><BodyShort className="report-text">{item[key]}</BodyShort></section>)}
    <dl className="record-fields">{fields.map(([label, key]) => item[key] && <div key={key}><dt>{label}</dt><dd>{item[key]}</dd></div>)}</dl>
    {item.advisory && <ExternalLink href={`https://github.com/${item.repo}/security/advisories/${item.advisory}`}>{item.advisory}</ExternalLink>}
    {item.pull && <ExternalLink href={item.pull}>Open patch pull request</ExternalLink>}
    {['open', 'irrelevant'].includes(item.review) && <div><Button size="small" variant="secondary" disabled={busy} onClick={() => change('/api/review', {repo: item.repo, id: item.id, decision}, `${item.id}: ${reviewNames[decision]}`)}>{decision === 'open' ? 'Restore to open' : 'Mark irrelevant'}</Button></div>}
  </div>;
}

function Records({ data, busy, change }) {
  const [query, setQuery] = useState(() => new URLSearchParams(location.search).get('project') || '');
  const [filter, setFilter] = useState('');
  const [sortOrder, setSort] = useState([{columnId: findingsPage ? 'created_at' : 'repo', direction: findingsPage ? 'desc' : 'asc'}]);
  const [expanded, setExpanded] = useState([]);
  const [page, setPage] = useState(1);
  function visibility(row) {
    const show = row.visibility === 'Private';
    if (!show || window.confirm(`List ${row.repo} on the public status page?`)) {
      change('/api/visibility', {repo: row.repo, public: show}, 'Project visibility saved.');
    }
  }
  const columns = findingsPage ? [
    {id: 'title', header: 'Finding', isRowHeader: true, bodyCell: r => <span className="cell-stack"><strong>{r.title}</strong><small>{r.id}</small></span>},
    {id: 'repo', header: 'Project'}, {id: 'state', header: 'Status'},
    {id: 'review', header: 'Review', bodyCell: r => reviewNames[r.review]}, {id: 'created_at', header: 'Created', bodyCell: r => r.created_at?.slice(0, 10) || 'Unknown'},
  ] : [
    {id: 'repo', header: 'Project', isRowHeader: true, bodyCell: r => <Link href={'/findings.html?project=' + encodeURIComponent(r.repo)}>{r.repo}</Link>},
    {id: 'visibility', header: 'Public listing'}, {id: 'count', header: 'Findings', align: 'right'},
    {id: 'actions', header: 'Actions', bodyCell: r => r.visibility !== 'Unlisted' && <Button size="small" variant="secondary" disabled={busy} onClick={() => visibility(r)}>{r.visibility === 'Private' ? 'Show publicly' : 'Hide'}</Button>},
  ];
  const gridColumns = columns.map(c => ({bodyCell: r => r[c.id], isSortable: c.id !== 'actions', ...c}));
  const search = query.trim().toLowerCase();
  const rows = (findingsPage ? data.findings : data.projects).filter(r => (!filter || r.review === filter) && [r.repo, r.title, r.id].some(v => v?.toLowerCase().includes(search)))
    .sort((a, b) => compareGridRows(a, b, sortOrder, r => r, idFor));
  const pages = Math.max(1, Math.ceil(rows.length / 20));
  const current = Math.min(page, pages);
  const label = findingsPage ? 'Findings' : 'Projects';
  const detailsPanel = {expandedRowIds: expanded, onExpandedRowIdsChange: setExpanded, getContent: item => <FindingDetail item={item} busy={busy} change={change}/>};
  return <Panel title={findingsPage ? `${rows.length} findings` : 'Project pool'}>
    <FilterableGrid label={label} query={query} onQueryChange={q => {setQuery(q); setPage(1);}} data={rows.slice((current - 1) * 20, current * 20)} columns={gridColumns}
      filters={findingsPage && <Select size="small" label="Review decision" hideLabel value={filter} onChange={e => {setFilter(e.target.value); setPage(1);}}><option value="">All decisions</option>{Object.entries(reviewNames).map(([key, text]) => <option value={key} key={key}>{text}</option>)}</Select>}
      defaultSettings={gridDefaults(gridColumns)} getRowId={idFor} tableProps={{layout: 'auto', sorting: {sortOrder, onSortOrderChange: value => {setSort(value); setPage(1);}}, ...(findingsPage && {detailsPanel}), emptyContent: `No matching ${label.toLowerCase()}.`}} />
    {pages > 1 && <Pagination className="findings-pagination" page={current} count={pages} onPageChange={setPage} srHeading={{tag: 'h2', text: 'Record pages'}} />}
  </Panel>;
}

function GithubSettings({ saved, change, busy }) {
  const [value, setValue] = useState('');
  async function save(event) {
    event.preventDefault();
    if (await change('/api/github-token', {token: value.trim()}, 'GitHub token saved.')) setValue('');
  }
  return <Panel title="GitHub access" description={saved ? 'A dashboard token is saved for the patch worker.' : 'Save a token for the patch worker to access private advisories.'}>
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
    sessionStorage.removeItem(storageKey);
    setData(null); setMessage(null); setPassword('');
  }
  async function request(path, body) {
    const response = await fetch(path, {cache: 'no-store', method: body ? 'POST' : 'GET', headers: {'X-Admin-Token': sessionStorage.getItem(storageKey) || '', 'Content-Type': 'application/json'}, body: body && JSON.stringify(body)});
    if (response.status === 401) {lock(); throw Error('Token rejected. Enter the admin token for this installation.');}
    if (!response.ok) throw Error(await response.text() || 'Request failed. Try refreshing.');
    return response.json();
  }
  async function refresh(path, body, success) {
    setBusy(true); setMessage(null);
    try {
      if (path) await request(path, body);
      setData(await request('/api/inventory'));
      if (success) setMessage({text: success});
      return true;
    } catch (error) {setMessage({error: true, text: error.message}); return false;}
    finally {setBusy(false);}
  }
  useEffect(() => {if (sessionStorage.getItem(storageKey)) refresh();}, []);
  function unlock(event) {
    event.preventDefault(); sessionStorage.setItem(storageKey, password.trim()); setPassword(''); refresh();
  }
  return <Shell area={findingsPage ? 'findings' : 'admin'}>
    <PageIntro title={title} description={findingsPage ? 'Review saved findings, submissions and patch progress.' : 'Manage project visibility and access to private advisories.'}
      action={data && <div className="table-actions"><Button variant="secondary" loading={busy} onClick={() => refresh()}>Refresh</Button><Button variant="tertiary" disabled={busy} onClick={lock}>Lock</Button></div>}/>
    <Notice message={message}/>
    {!data ? <form className="stack sign-in" onSubmit={unlock}><TextField label="Admin token" type="password" autoComplete="current-password" value={password} onChange={e => setPassword(e.target.value)}/><div><Button loading={busy} disabled={!password || busy} type="submit">Unlock dashboard</Button></div></form>
      : <><Records data={data} change={refresh} busy={busy}/>{!findingsPage && <GithubSettings saved={data.github_token_saved} change={refresh} busy={busy}/>}</>}
  </Shell>;
}
createRoot(document.getElementById('root')).render(<Desk/>);
