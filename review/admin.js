'use strict';
const byId = id => document.getElementById(id);
const findingPage = location.pathname !== '/';
const tokenKey = 't4p-admin-token';
let data;
const node = (tag, text) => {
  const el = document.createElement(tag);
  if (text != null) el.textContent = text;
  return el;
};
function link(text, href) {
  const el = node('a', text);
  el.href = href;
  return el;
}
function lock() {
  data = null;
  sessionStorage.removeItem(tokenKey);
  byId('results').replaceChildren();
  byId('login').hidden = false;
  byId('desk').hidden = true;
  byId('token').value = '';
  byId('notice').textContent = '';
}
async function request(path, init = {}) {
  const response = await fetch(path, { ...init, cache: 'no-store', headers: {
    'X-Admin-Token': sessionStorage.getItem(tokenKey) || '', 'Content-Type': 'application/json',
  }});
  if (response.status === 401) {
    lock();
    throw Error('Token rejected. Enter the admin token for this installation.');
  }
  if (!response.ok) throw Error(await response.text() || 'Request failed. Try refreshing.');
  return response.json();
}
function projects(query) {
  const table = node('table');
  table.append(node('caption', 'Project pool'));
  const header = table.createTHead().insertRow();
  for (const label of ['Project', 'Public listing', 'Findings']) header.append(node('th', label));
  const body = table.createTBody();
  for (const item of data.projects.filter(p => p.repo.toLowerCase().includes(query))) {
    const row = body.insertRow();
    const cell = row.insertCell();
    cell.append(link(item.repo, '/findings.html?project=' + encodeURIComponent(item.repo)));
    const visibility = row.insertCell();
    visibility.textContent = item.visibility;
    if (item.visibility !== 'Unlisted') {
      const show = item.visibility === 'Private';
      const action = node('button', show ? 'Show publicly' : 'Hide');
      action.onclick = async () => {
        if (show && !confirm(`List ${item.repo} on the public status page?`)) return;
        action.disabled = true;
        try {
          await request('/api/visibility', {method: 'POST', body: JSON.stringify({repo: item.repo, public: show})});
          await refresh('Project visibility saved.');
        } catch (error) { byId('notice').textContent = error.message; }
        finally { action.disabled = false; }
      };
      visibility.append(' ', action);
    }
    row.insertCell().textContent = item.count;
  }
  return body.rows.length ? table : node('p', 'No matching projects.');
}
function reviewLabel(value) {
  return value === 'in_flight' ? 'In progress' : value[0].toUpperCase() + value.slice(1);
}
function findingRow(item) {
  const row = node('details');
  const summary = node('summary');
  summary.append(node('strong', item.title), node('small', `${item.repo} · ${item.id} · ${item.state} · ${reviewLabel(item.review)}`));
  row.append(summary);
  const facts = node('dl');
  for (const [label, key] of [['Severity', 'severity'], ['Confidence', 'confidence'], ['Category', 'category'], ['CWE', 'cwe'],
    ['Language', 'language'], ['Created', 'created_at'], ['Updated', 'updated_at'], ['GitHub', 'github'], ['Patch', 'patch']]) {
    if (item[key]) facts.append(node('dt', label), node('dd', item[key]));
  }
  row.append(facts);
  for (const key of ['summary', 'remediation idea']) {
    if (item[key]) row.append(node('h3', reviewLabel(key)), node('p', item[key]));
  }
  if (item.advisory) row.append(link(item.advisory, `https://github.com/${item.repo}/security/advisories/${item.advisory}`));
  if (item.pull) row.append(link('Open patch pull request', item.pull));
  if (['open', 'irrelevant'].includes(item.review)) {
    const decision = item.review === 'open' ? 'irrelevant' : 'open';
    const action = node('button', decision === 'open' ? 'Restore to open' : 'Mark irrelevant');
    action.onclick = async () => {
      action.disabled = true;
      try {
        await request('/api/review', {method: 'POST', body: JSON.stringify({repo: item.repo, id: item.id, decision})});
        await refresh(`${item.id}: ${reviewLabel(decision)}`);
      } catch (error) { byId('notice').textContent = error.message; }
      finally { action.disabled = false; }
    };
    row.append(action);
  }
  return row;
}
function render() {
  if (!data) return;
  const query = byId('search').value.trim().toLowerCase();
  const results = byId('results');
  if (!findingPage) {
    results.replaceChildren(projects(query), link('Browse all findings', '/findings.html'));
    return;
  }
  const filter = byId('filter').value.toLowerCase();
  const items = data.findings.filter(f => `${f.repo} ${f.id} ${f.title}`.toLowerCase().includes(query) && (!filter || f.review === filter));
  results.replaceChildren(node('h2', `${items.length} ${items.length === 1 ? 'finding' : 'findings'}`), ...items.map(findingRow));
  if (!items.length) results.append(node('p', data.findings.length ? 'Change the search or decision filter to see other findings.' : 'No saved findings in the project workspaces.'));
}
async function refresh(message = '') {
  const key = sessionStorage.getItem(tokenKey);
  byId('notice').textContent = 'Reading saved records…';
  byId('notice').setAttribute('aria-busy', 'true');
  byId('refresh').disabled = true;
  try {
    const inventory = await request('/api/inventory');
    if (sessionStorage.getItem(tokenKey) !== key) return;
    data = inventory;
    byId('desk').hidden = false;
    byId('login').hidden = true;
    byId('notice').textContent = message;
    render();
  } catch (error) { byId('notice').textContent = error.message; }
  finally { byId('refresh').disabled = false; byId('notice').removeAttribute('aria-busy'); }
}
byId('login').onsubmit = event => {
  event.preventDefault();
  sessionStorage.setItem(tokenKey, byId('token').value.trim());
  byId('token').value = '';
  refresh();
};
byId('lock').onclick = lock;
byId('refresh').onclick = () => refresh();
byId('search').oninput = render;
byId('filter').onchange = render;
byId('review-filter').hidden = !findingPage;
byId('search').value = new URLSearchParams(location.search).get('project') || '';
if (sessionStorage.getItem(tokenKey)) refresh();
