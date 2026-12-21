import React, { useEffect, useRef, useState } from 'react';
import { createRoot } from 'react-dom/client';
import { ActionMenu, Alert, BodyShort, Button, Dialog, ExpansionCard, Heading, Link, Pagination, ProgressBar, Select, Switch, TextField, Textarea } from '@navikt/ds-react';
import { MenuElipsisVerticalIcon } from '@navikt/aksel-icons';
import { ExternalLink, MarkdownText, Notice, PageIntro, Panel, Shell, SpendTotal, StatusTag, Timestamp, formatUsd, useConfirmDialog } from './shared';
import { compareGridRows, FilterableGrid, gridDefaults } from './grid';
import { StageCards, stageNames } from './stages';
import { ModelCatalogProvider, ModelCatalogStatus, ModelPicker, ModelPolicySettings, ProviderKeys, modelChain } from './models';
import { AutosaveStatus, useAutosave } from './autosave.jsx';
import { WorkingStepper } from './stepper.jsx';
import { sortFromParam, sortParam, useListQuery } from './query';

const findingsPage = location.pathname !== '/';
const title = findingsPage ? 'Findings' : 'Admin dashboard';
const storageKey = 't4p-admin-token';
const reviewNames = {
  open: 'Not submitted',
  not_applicable: 'Not eligible',
  submitted: 'Submitted',
  uncertain: 'Uncertain',
  in_flight: 'Submitting',
  blocked: 'Blocked',
  irrelevant: 'Dismissed',
};
const reviewOrder = ['open', 'in_flight', 'submitted', 'uncertain', 'blocked', 'irrelevant', 'not_applicable'];
const advisoryNames = { draft: 'Advisory draft', published: 'Advisory published', closed: 'Advisory closed' };
const releasePatchNames = {
  preparing: 'Preparing patch', publishing: 'Publishing patch', revising: 'Revising patch',
  proposal_ready: 'Patch ready', needs_review: 'Patch needs review',
  retryable_error: 'Patch error', revision_failed: 'Patch failed',
  pull_request_opened: 'PR open', pull_request_merged: 'PR merged',
  pull_request_closed: 'PR closed', advisory_closed: 'Advisory closed',
};
const releaseTones = {
  draft: 'info', published: 'success', closed: 'neutral',
  preparing: 'info', publishing: 'info', revising: 'info', proposal_ready: 'info',
  needs_review: 'warning', retryable_error: 'warning', revision_failed: 'danger',
  pull_request_opened: 'info', pull_request_merged: 'success',
  pull_request_closed: 'neutral', advisory_closed: 'neutral',
};
const severityTones = { critical: 'danger', high: 'danger', medium: 'warning', low: 'info', info: 'neutral' };
const confidenceTones = { confirmed: 'success', high: 'info', medium: 'warning', low: 'neutral' };
const severityOrder = ['info', 'low', 'medium', 'high', 'critical'];
const confidenceOrder = ['low', 'medium', 'high', 'confirmed'];
const ratingTag = (value, tones) => value
  ? <StatusTag value={String(value).toLowerCase()} label={String(value).toUpperCase()} tone={tones[String(value).toLowerCase()]}/> : '—';
const ratingRank = (value, order) => {
  const index = order.indexOf(String(value || '').toLowerCase());
  return index < 0 ? null : index;
};
// Sort ratings by meaning rather than by their display text.
const sortValues = row => ({ ...row, severity: ratingRank(row.severity, severityOrder),
  confidence: ratingRank(row.confidence, confidenceOrder) });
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

const findingBlocks = (item, index) => {
  const lines = [`## ${index + 1}. ${item.repo} · ${item.id}${item.title ? ` — ${item.title}` : ''}`];
  const meta = [['Severity', item.severity], ['Confidence', item.confidence], ['Category', item.category],
    ['CWE', item.cwe], ['Language', item.language], ['Scan result', item.state], ['Commit', item.commit]]
    .filter(([, value]) => value);
  for (const [label, value] of meta) lines.push(`- **${label}:** ${value}`);
  if (item.related_repos?.length) lines.push(`- **Related repositories:** ${item.related_repos.join(', ')}`);
  if (item.suggested_owner) lines.push(`- **Suggested owner:** ${item.suggested_owner}`);
  if (item.advisory) lines.push(`- **GitHub advisory:** ${item.advisory}`);
  if (item.summary) lines.push('', '### Summary', '', String(item.summary).trim());
  if (item.remediation) lines.push('', '### Remediation idea', '', String(item.remediation).trim());
  if (item.rejection_reason) lines.push('', '### Rejection notes', '', String(item.rejection_reason).trim());
  if (item.sources?.length) lines.push('', '### Affected source', '',
    ...item.sources.map(source => `- \`${source.label}\`${source.url ? ` (${source.url})` : ''}`));
  if (item.cross_repo_context) lines.push('', '### Cross-repository context', '', String(item.cross_repo_context).trim());
  return lines.join('\n');
};

function findingsClipboardText(items) {
  const intro = 'Fix the security findings below. Work through each one, verify the issue in the source, apply the smallest safe fix, and add or update tests where practical. Keep each finding ID in your summary of changes.';
  return [intro, `Findings: ${items.length}`, ...items.map(findingBlocks)].join('\n\n');
}

async function writeClipboard(text) {
  if (navigator.clipboard?.writeText) {
    try { await navigator.clipboard.writeText(text); return true; } catch {}
  }
  const area = document.createElement('textarea');
  area.value = text;
  area.setAttribute('readonly', '');
  area.style.position = 'fixed';
  area.style.opacity = '0';
  document.body.appendChild(area);
  area.select();
  let copied = false;
  try { copied = document.execCommand('copy'); } catch {}
  area.remove();
  return copied;
}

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

// The merged GitHub column follows CodeCome's scan result with our own final
// step: submit an advisory and/or pull request. One status keeps the last
// stages legible instead of spreading them over several look-alike columns.
function releaseStatus(item) {
  if (item.patch) return { label: releasePatchNames[item.patch] || item.patch, tone: releaseTones[item.patch] || 'info' };
  if (item.github) return { label: advisoryNames[item.github] || item.github, tone: releaseTones[item.github] || 'info' };
  if (item.review === 'submitted') {
    const label = item.method === 'advisory' ? 'Advisory created' : item.method === 'report' ? 'Report created' : 'Submitted';
    return { label, tone: 'success' };
  }
  if (item.review === 'in_flight') return { label: 'Submitting', tone: 'info' };
  if (item.review === 'uncertain') return { label: 'Uncertain', tone: 'warning' };
  if (item.review === 'blocked') return { label: 'Blocked', tone: 'danger' };
  if (item.review === 'irrelevant') return { label: 'Dismissed', tone: 'neutral' };
  if (item.review === 'not_applicable') return { label: 'Not eligible', tone: 'neutral' };
  if (item.verified && item.summary) return { label: 'Ready', tone: 'info' };
  if (item.verified) return { label: 'Report pending', tone: 'warning' };
  return { label: 'Not ready', tone: 'neutral' };
}

function Submission({ item, request, change, busy, decision, onAsk }) {
  const [mode, setMode] = useState('report'), [preview, setPreview] = useState(null), [advisory, setAdvisory] = useState('');
  const [loading, setLoading] = useState(false), [error, setError] = useState('');
  const [confirm, confirmDialog] = useConfirmDialog();
  const identity = {repo: item.repo, id: item.id, manual: true};
  const ask = <Button size="small" variant="tertiary" disabled={busy} onClick={onAsk}>Ask about this finding</Button>;
  async function prepare() {
    setLoading(true); setError(''); setPreview(null);
    try {setPreview(await request('/api/submission/preview', {...identity, mode}));}
    catch (e) {setError(e.message);}
    finally {setLoading(false);}
  }
  if (['uncertain', 'in_flight'].includes(item.review)) {
    const reconcile = ghsa => change('/api/submission/reconcile', {...identity, advisory: ghsa}, 'Submission record updated.');
    return <section className="stack"><Heading level="4" size="small">Reconcile GitHub submission</Heading>
      <BodyShort>Check GitHub before changing this record. An unresolved submission cannot be sent again.</BodyShort>
      <div className="form-row"><TextField size="small" label="GitHub advisory ID" value={advisory} onChange={e => setAdvisory(e.target.value)}/>
        <Button size="small" disabled={busy || !advisory.trim()} onClick={() => reconcile(advisory.trim())}>Verified submitted</Button>
        <Button size="small" variant="secondary" disabled={busy} onClick={async () => {
          if (await confirm({title: 'Mark as not submitted?', description: 'Only do this after checking GitHub. The finding becomes eligible to send again.',
            confirmLabel: 'Verified not submitted', danger: true})) reconcile('');
        }}>Verified not submitted</Button></div>
      <div className="finding-actions">{ask}</div>{confirmDialog}</section>;
  }
  const canSubmit = ['open', 'blocked'].includes(item.review) && item.verified;
  const canDismiss = ['open', 'irrelevant'].includes(item.review);
  return <section className="stack">
    {item.review === 'blocked' && <Alert variant="warning" size="small">
      <BodyShort>{blockedNames[item.blocked_reason] || 'GitHub would not accept a private report for this repository.'}</BodyShort>
      {(item.policy_url || item.issue_url) && <div className="form-row">
        {item.policy_url && <ExternalLink href={item.policy_url}>Repository security policy</ExternalLink>}
        {item.issue_url && <ExternalLink href={item.issue_url}>Enablement issue</ExternalLink>}
      </div>}
    </Alert>}
    {canSubmit && <>
      {error && <BodyShort role="alert">{error}</BodyShort>}
      {preview && <div className="submission-preview">
        <Heading level="4" size="xsmall">GitHub payload for {item.repo}</Heading>
        <pre className="finding-content">{JSON.stringify(preview.payload, null, 2)}</pre>
      </div>}
    </>}
    <div className="finding-actions">
      {canSubmit && <>
        <Select className="submission-type" size="small" label="Submission type" hideLabel
          disabled={busy || loading} value={mode} onChange={e => {setMode(e.target.value); setPreview(null);}}>
          <option value="report">Submit as private report</option>
          <option value="advisory">Submit as draft advisory</option>
        </Select>
        <Button size="small" variant="secondary" loading={loading} disabled={busy} onClick={prepare}>Preview submission</Button>
        {preview && <Button size="small" disabled={busy}
          onClick={() => change('/api/submission/send', {...identity, mode, digest: preview.digest}, 'Submitted to GitHub.')}>
          {mode === 'report' ? 'Send private report' : 'Create draft advisory'}
        </Button>}
      </>}
      <span className="finding-actions-spacer"/>
      {ask}
      {canDismiss && <Button size="small" variant="secondary" data-color={decision === 'irrelevant' ? 'danger' : undefined}
        className={decision === 'irrelevant' ? 'finding-dismiss' : undefined}
        disabled={busy} onClick={() => change('/api/review', {repo: item.repo, id: item.id, decision}, `${item.id}: ${decision === 'open' ? 'Restored' : 'Dismissed'}`)}>
        {decision === 'open' ? 'Restore finding' : 'Dismiss finding'}
      </Button>}
    </div>
  </section>;
}

function FindingDiscussion({ item, open, onClose, request, change }) {
  const [messages, setMessages] = useState([]);
  const [revision, setRevision] = useState(null);
  const [original, setOriginal] = useState(null);
  const [question, setQuestion] = useState('');
  const [models, setModels] = useState([]);
  const [loading, setLoading] = useState(false);
  const [historyLoading, setHistoryLoading] = useState(false);
  const [error, setError] = useState('');
  useEffect(() => {
    if (!open) return;
    let stopped = false;
    setError(''); setHistoryLoading(true);
    request(`/api/finding/discussion?repo=${encodeURIComponent(item.repo)}&id=${encodeURIComponent(item.id)}`)
      .then(result => {
        if (stopped) return;
        setMessages(result.messages || []); setRevision(result.revision || null); setOriginal(result.original || null);
      })
      .catch(e => {if (!stopped) setError(e.message);})
      .finally(() => {if (!stopped) setHistoryLoading(false);});
    return () => {stopped = true;};
  }, [open, item.repo, item.id]);
  async function send() {
    const text = question.trim();
    if (!text || loading) return;
    setLoading(true); setError('');
    try {
      const result = await request('/api/finding/ask', {repo: item.repo, id: item.id, question: text, models});
      setMessages(result.messages || []); setRevision(result.revision || null); setOriginal(result.original || null);
      setQuestion('');
      change();
    } catch (e) {setError(e.message);}
    finally {setLoading(false);}
  }
  async function apply() {
    setError('');
    if (await change('/api/finding/apply', {repo: item.repo, id: item.id}, 'Revision applied to the report.')) onClose();
  }
  const defaultModel = item.run_model || 'the configured default model';
  return <Dialog open={open} onOpenChange={value => {if (!value) onClose();}}>
    <Dialog.Popup width="large">
      <Dialog.Header><Dialog.Title>Ask about {item.id}</Dialog.Title></Dialog.Header>
      <Dialog.Body>
        <div className="stack finding-discussion">
          {revision && <Alert variant="info" size="small">
            <BodyShort>Revision {revision.number} is shown on the finding. Apply it to the report when you want automatic submission to use it too.</BodyShort>
          </Alert>}
          <div className="finding-discussion-log" aria-live="polite">
            {historyLoading ? <BodyShort className="muted">Loading discussion…</BodyShort>
              : messages.length ? messages.map((message, index) => <div key={`${message.at || ''}-${index}`}
                  className={`finding-message ${message.role === 'user' ? 'is-user' : 'is-agent'}`}>
                  <BodyShort size="small" className="muted">{message.role === 'user' ? 'You' : 'Finding agent'}{message.model ? ` · ${message.model}` : ''}</BodyShort>
                  {message.role === 'assistant' ? <MarkdownText>{message.text}</MarkdownText> : <BodyShort>{message.text}</BodyShort>}
                </div>)
              : <BodyShort className="muted">Ask the agent to explain, simplify or reword the finding. It reads the saved report and source snapshot.</BodyShort>}
          </div>
          {error && <BodyShort role="alert">{error}</BodyShort>}
          <Textarea label="Question" description="For example: explain this more simply, or reword the summary and remediation idea." rows={4}
            value={question} onChange={e => setQuestion(e.target.value)}/>
          <ModelPicker value={models} onChange={value => setModels(value.slice(-1))} label="Agent model" showChain={false}
            description={`Leave blank to use ${defaultModel}. The agent runs through OpenCode and uses tokens.`}/>
          <div className="finding-actions">
            <Button loading={loading} disabled={loading || !question.trim()} onClick={send}>Ask agent</Button>
            {revision && <Button variant="secondary" disabled={loading} onClick={apply}>Apply revision to report</Button>}
            <span className="finding-actions-spacer"/>
            {original && <BodyShort size="small" className="muted">The original report text stays available with “Show original”.</BodyShort>}
          </div>
        </div>
      </Dialog.Body>
    </Dialog.Popup>
  </Dialog>;
}

function detailValue(key, value) {
  if (['created_at', 'updated_at', 'submitted_at'].includes(key)) return <Timestamp value={value}/>;
  if (key === 'severity') return ratingTag(value, severityTones);
  if (key === 'confidence') return ratingTag(value, confidenceTones);
  if (key === 'github' || key === 'patch') return <StatusTag value={value} label={key === 'github' ? advisoryNames[value] || value : releasePatchNames[value] || value}
    tone={releaseTones[value]}/>;
  return value;
}

// A saved finding proves recon and hypothesis ran. Counter-analysis and
// validation are only marked complete when the scan result proves they
// finished; a pending finding may still be waiting on either of them.
// Reporting and submission are inferred from the saved report and ledger.
function findingPhaseProgress(item) {
  const completed = new Set([1, 2]);
  const terminal = item.state === 'Rejected' || item.state === 'Duplicate';
  const submissionStarted = ['submitted', 'in_flight', 'uncertain', 'blocked'].includes(item.review);
  if (terminal) {
    completed.add(3);
    if (submissionStarted) {
      completed.add(4);
      completed.add(6);
      if (item.review === 'submitted') completed.add(7);
    }
    return { completed, active: submissionStarted ? 7 : 3 };
  }
  const validated = item.state === 'Confirmed' || item.state === 'Exploited';
  if (validated) {
    completed.add(3);
    completed.add(4);
  }
  if (item.state === 'Exploited') completed.add(5);
  const reported = validated && Boolean(item.summary);
  if (reported) completed.add(6);
  if (item.review === 'submitted') completed.add(7);
  let active = 6;
  if (item.state === 'Pending') active = 3;
  else if (item.review === 'submitted') active = 7;
  else if (reported) active = item.review === 'irrelevant' ? 6 : 7;
  return { completed, active };
}

function FindingProgress({ item }) {
  const { completed, active } = findingPhaseProgress(item);
  const running = item.state === 'Pending' || item.review === 'in_flight';
  return <section className="finding-stepper">
    <div className="finding-stepper-scroll">
      <WorkingStepper aria-label="Scan and submission phases" orientation="horizontal" activeStep={active}>
        {stageNames.map((name, index) => {
          const current = index + 1 === active;
          return <WorkingStepper.Step key={name} interactive={false} completed={completed.has(index + 1)}
            working={current && running}>{name}</WorkingStepper.Step>;
        })}
      </WorkingStepper>
    </div>
  </section>;
}

function FindingDetail({ item, change, busy, request }) {
  const fields = [['Severity', 'severity'], ['Confidence', 'confidence'], ['Category', 'category'], ['CWE', 'cwe'], ['Language', 'language'],
    ['Created', 'created_at'], ['Updated', 'updated_at'], ['Submitted', 'submitted_at'], ['Advisory state', 'github'], ['Pull request', 'patch'], ['Patch step', 'patch_step']];
  const decision = item.review === 'open' ? 'irrelevant' : 'open';
  const [showOriginal, setShowOriginal] = useState(false);
  const [asking, setAsking] = useState(false);
  const summary = showOriginal && item.original_summary !== undefined ? item.original_summary : item.summary;
  const remediation = showOriginal && item.original_remediation !== undefined ? item.original_remediation : item.remediation;
  return <div className="detail-body">
    <Heading level="3" size="small">{item.id}: {item.title}</Heading>
    <FindingProgress item={item}/>
    {item.revision && <div className="finding-revision">
      <BodyShort size="small">Showing agent revision {item.revision}{item.revision_applied ? ', applied to the report' : ''}.</BodyShort>
      <Button size="small" variant="tertiary" onClick={() => setShowOriginal(value => !value)}>
        {showOriginal ? 'Show latest revision' : 'Show original'}
      </Button>
    </div>}
    {item.rejection_reason && <section className="finding-report-section finding-rejection">
      <Heading level="4" size="xsmall">Why this was rejected</Heading>
      <MarkdownText>{item.rejection_reason}</MarkdownText>
    </section>}
    {[['Summary', summary], ['Remediation idea', remediation]].map(([label, value]) => value && <section key={label} className="finding-report-section">
      <Heading level="4" size="xsmall">{label}</Heading>
      <MarkdownText>{value}</MarkdownText>
    </section>)}
    {item.sources?.length > 0 && <section className="finding-report-section">
      <Heading level="4" size="xsmall">Affected source</Heading>
      <ul className="source-link-list">{item.sources.map(source =>
        <li key={source.url}><ExternalLink href={source.url}>{source.label}</ExternalLink></li>)}</ul>
    </section>}
    {item.cross_repo && <section className="finding-report-section">
      <Heading level="4" size="xsmall">Cross-repository context</Heading>
      <BodyShort size="small">This finding crosses a repository boundary. The scanned project still owns the submission.</BodyShort>
      {item.related_repos?.length > 0 && <ul className="source-link-list">{item.related_repos.map(repo =>
        <li key={repo}><ExternalLink href={`https://github.com/${repo}`}>{repo}</ExternalLink></li>)}</ul>}
      {item.suggested_owner && <BodyShort size="small">Suggested owner: {item.suggested_owner}</BodyShort>}
      {item.cross_repo_context && <MarkdownText>{item.cross_repo_context}</MarkdownText>}
    </section>}
    <dl className="record-fields">{fields.map(([label, key]) => item[key] && <div key={key}><dt>{label}</dt><dd>{detailValue(key, item[key])}</dd></div>)}</dl>
    {item.advisory && <ExternalLink href={`https://github.com/${item.repo}/security/advisories/${item.advisory}`}>{item.advisory}</ExternalLink>}
    {item.pull && <ExternalLink href={item.pull}>Open patch pull request</ExternalLink>}
    <Submission item={item} change={change} busy={busy} request={request} decision={decision} onAsk={() => setAsking(true)}/>
    {asking && <FindingDiscussion item={item} open={asking} onClose={() => setAsking(false)} request={request} change={change}/>}
  </div>;
}

// Pick an entrypoint, then one of its models (searched as you type) or type a model ID.
function ModelForm({ repo = null, saved, change, inherited, endpoint = '/api/patch-model', label, description }) {
  const initial = modelChain(saved);
  const [value, setValue] = useState(initial);
  useEffect(() => {setValue(modelChain(saved));}, [repo, JSON.stringify(saved)]);
  label = label || (repo ? 'Project patch model' : 'Default models');
  const status = useAutosave(value, initial, models => change(endpoint, {repo, models}, null));
  return <div className="model-autosave">
    <ModelPicker label={label} value={value} onChange={setValue}
      description={description || (repo ? `Leave blank to inherit ${inherited || 'the default models'}.` : 'Leave blank to use the built-in default.')}/>
    <AutosaveStatus status={status}/>
  </div>;
}

const relationKinds = [
  ['runtime-backend', 'Calls a backend service'],
  ['auth-proxy', 'Auth proxy or sidecar'],
  ['shared-library', 'Shared library'],
  ['contract', 'Shared contract'],
  ['deployment', 'Deployment dependency'],
];
const relationDirections = [
  ['outbound', 'This project calls the related project'],
  ['inbound', 'The related project calls this project'],
  ['bidirectional', 'Both directions'],
];
const relationValidations = [
  ['static', 'Static context only'],
  ['compose', 'Run it for validation'],
];

function RelationSettings({ repo, relations, busy, change }) {
  const [target, setTarget] = useState('');
  const [kind, setKind] = useState('runtime-backend');
  const [direction, setDirection] = useState('outbound');
  const [validation, setValidation] = useState('static');
  const [image, setImage] = useState('');
  const [port, setPort] = useState('8080');
  const [health, setHealth] = useState('');
  const edges = relations?.edges || [];
  useEffect(() => {setTarget(''); setImage(''); setHealth('');}, [repo]);
  function save(event) {
    event.preventDefault();
    const edge = {from: repo, to: target.trim(), kind, direction, validation};
    if (validation === 'compose') {
      const parsed = Number(port);
      if (!image.trim() || !Number.isInteger(parsed) || parsed < 1 || parsed > 65535) return;
      edge.runtime = {mode: 'image', image: image.trim(), port: parsed};
      if (health.trim()) edge.runtime.health = health.trim();
    }
    change('/api/relations', {action: 'save', edge}, 'Related repository saved.');
    setTarget('');
  }
  function remove(edge) {
    return change('/api/relations', {action: 'delete', from: edge.from, to: edge.to, source: edge.source},
      edge.source === 'inferred' ? 'Inferred relation dismissed.' : 'Related repository removed.');
  }
  function infer() {
    return change('/api/relations', {action: 'infer', repo}, 'Inferred relations refreshed.');
  }
  return <section className="stack relation-settings">
    <div>
      <Heading level="4" size="xsmall">Related repositories</Heading>
      <BodyShort size="small" className="muted">Related repositories are cloned read-only under <code>context/</code> for the next run. Findings still belong to this project; the context helps the agent check reachability and mitigations.</BodyShort>
    </div>
    {edges.length ? <ul className="relation-list">{edges.map(edge => {
      const other = edge.from === repo ? edge.to : edge.from;
      return <li key={`${edge.from}-${edge.to}`}>
        <div className="relation-main">
          <strong>{other}</strong>
          <BodyShort size="small">{edge.kind} · {edge.direction} · {edge.validation}</BodyShort>
          {edge.source === 'inferred' && <BodyShort size="small" className="muted">Inferred{edge.confidence ? ` (${edge.confidence})` : ''}{edge.evidence?.length ? ` · ${edge.evidence[0]}` : ''}</BodyShort>}
          {edge.source === 'declared' && edge.runtime && <BodyShort size="small" className="muted">{edge.runtime.mode === 'image' ? edge.runtime.image : edge.runtime.file} · port {edge.runtime.port}</BodyShort>}
        </div>
        <Button size="small" variant="tertiary" disabled={busy} onClick={() => remove(edge)}>{edge.source === 'inferred' ? 'Dismiss' : 'Remove'}</Button>
      </li>;
    })}</ul> : <BodyShort size="small" className="muted">No related repository is configured yet.</BodyShort>}
    <form className="relation-form" onSubmit={save}>
      <TextField label="Related repository" description="owner/name. It is reference context, not a second advisory target." value={target} onChange={e => setTarget(e.target.value)} required/>
      <Select label="Relation" value={kind} onChange={e => setKind(e.target.value)}>{relationKinds.map(([value, label]) => <option key={value} value={value}>{label}</option>)}</Select>
      <Select label="Direction" value={direction} onChange={e => setDirection(e.target.value)}>{relationDirections.map(([value, label]) => <option key={value} value={value}>{label}</option>)}</Select>
      <Select label="Validation" value={validation} onChange={e => setValidation(e.target.value)}>{relationValidations.map(([value, label]) => <option key={value} value={value}>{label}</option>)}</Select>
      {validation === 'compose' && <>
        <TextField label="Image" description="A prebuilt image for phases 4-5. The service runs in Docker, never on the host." value={image} onChange={e => setImage(e.target.value)}/>
        <TextField label="Port" type="number" value={port} onChange={e => setPort(e.target.value)}/>
        <TextField label="Health path" description="Optional. For example /actuator/health." value={health} onChange={e => setHealth(e.target.value)}/>
      </>}
      <Button type="submit" disabled={busy || !target.trim() || (validation === 'compose' && !image.trim())}>Add relation</Button>
      <Button type="button" variant="secondary" disabled={busy} onClick={infer}>Refresh inferred edges</Button>
    </form>
  </section>;
}

function ProjectSettings({ row, data, busy, change, close }) {
  return <Dialog open onOpenChange={open => {if (!open) close();}}>
    <Dialog.Popup width="large">
      <Dialog.Header><Dialog.Title>Overrides for {row.repo}</Dialog.Title></Dialog.Header>
      <Dialog.Body><div className="stack">
        <StageCards profile={data.stages} repo={row.repo} change={change} busy={busy}/>
        <ModelForm repo={row.repo} saved={row.model} inherited={data.default_model} change={change}/>
        <RelationSettings repo={row.repo} relations={data.relations?.[row.repo]} busy={busy} change={change}/>
      </div></Dialog.Body>
    </Dialog.Popup>
  </Dialog>;
}

const runStateNames = {running: 'Running', done: 'Finished', failed: 'Failed', interrupted: 'Interrupted'};
const patchStatusNames = {
  preparing: 'Preparing', publishing: 'Publishing', revising: 'Revising',
  proposal_ready: 'Proposal ready', needs_review: 'Needs review',
  retryable_error: 'Temporary error', retry_requested: 'Retry requested', revision_failed: 'Revision failed',
  pull_request_opened: 'Draft PR open', pull_request_merged: 'Merged',
  pull_request_closed: 'Closed', advisory_closed: 'Advisory closed',
};
const activePatch = new Set(['preparing', 'publishing', 'revising']);

function PatchJobs({ jobs = [], query = "", change, busy }) {
  if (!jobs.length) return null;
  const search = query.trim().toLowerCase();
  const visible = jobs.filter(job => !search || [job.repo, job.ghsa, job.step, job.status,
    patchStatusNames[job.status]].some(value => String(value || "").toLowerCase().includes(search)));
  return <Panel title="Patch jobs" description="Private advisories the worker is preparing or watching, filtered by the same search as findings.">
    {visible.length ? <ul className="patch-job-list">
      {visible.map(job => <li key={`${job.repo}#${job.ghsa}`}>
        <div className="patch-job-main">
          <ExternalLink href={`https://github.com/${job.repo}/security/advisories/${job.ghsa}`}>{job.ghsa}</ExternalLink>
          <span className="muted">{job.repo}{Number.isInteger(job.revision) ? ` · revision ${job.revision}` : ''}</span>
        </div>
        <div className="patch-job-state">
          <StatusTag value={job.status} label={patchStatusNames[job.status] || job.status}/>
          {activePatch.has(job.status) && <span className="spinner" aria-hidden="true"/>}
          <span className="patch-job-step">{job.step || patchStatusNames[job.status] || job.status}</span>
        </div>
        <div className="patch-job-meta">
          {job.status === 'retryable_error' && <Button size="small" variant="secondary" disabled={busy}
            onClick={() => change('/api/patch-retry', {repo: job.repo, ghsa: job.ghsa}, `Retry requested for ${job.ghsa}.`)}>
            Retry
          </Button>}
          {job.url && <ExternalLink href={job.url}>Draft PR</ExternalLink>}
          <Timestamp value={job.updated_at}/>
        </div>
      </li>)}
    </ul> : <BodyShort className="muted">No patch jobs match the current search.</BodyShort>}
  </Panel>;
}

function stageName(phase) {
  if (!phase) return 'Preparing workspace';
  const name = stageNames[Number(phase) - 1];
  return name ? `Phase ${phase}: ${name}` : 'Unknown stage';
}

function phaseLabel(phase) {
  if (!phase) return 'Preparing workspace';
  return stageNames[Number(phase) - 1] || `Phase ${phase}`;
}

// The scanner logs a running and a done event for every phase, so the raw
// history repeats the same instant at the end of one stage and the start of
// the next. Collapse it to one row per stage and keep only its completion time.
function compactStages(run) {
  const latest = new Map();
  for (const event of run?.history || []) {
    if (event && event.phase !== undefined && event.phase !== null) latest.set(String(event.phase), event);
  }
  return ['', '1', '2', '3', '4', '5', '6'].filter(key => latest.has(key)).map(key => ({
    ...latest.get(key),
    key,
    name: key ? stageNames[Number(key) - 1] || `Phase ${key}` : 'Prepare workspace',
  }));
}

const resumePoint = run => run?.phase ? stageName(run.phase) : 'the start of the run';

function Activity({ row, queued, onOpen }) {
  const run = row.run;
  const openable = Boolean(run || row.running || queued);
  let content;
  if (row.running) {
    content = <>
      <span className="spinner" aria-hidden="true"/>
      <span className="activity-state">Running</span>
      <span className="activity-detail">{phaseLabel(run?.phase)}</span>
    </>;
  } else if (queued) {
    content = <span className="activity-state">Queued</span>;
  } else if (run && ['failed', 'interrupted'].includes(run.state)) {
    content = <>
      <span className={`activity-dot is-${run.state}`} aria-hidden="true"/>
      <span className="activity-state">{runStateNames[run.state]}</span>
      <span className="activity-detail">{phaseLabel(run.phase)}</span>
    </>;
  } else {
    content = <span className="activity-detail">Idle</span>;
  }
  return openable
    ? <button type="button" className="activity-cell" onClick={onOpen} title="Open run details"
        aria-label={`Open run details for ${row.repo}`}>{content}</button>
    : <span className="activity-cell is-static">{content}</span>;
}

function RunDetails({ row, queued, busy, change, close }) {
  const run = row.run;
  const stages = compactStages(run);
  const current = stages.length ? stages[stages.length - 1].key : '';
  const currentIndex = stages.findIndex(stage => stage.key === current);
  const activeStep = run && stages.length > 0 && !(run.state === 'done' && !run.running)
    ? Math.max(1, currentIndex + 1) : stages.length + 1;
  const start = resumePoint(run);
  const canResume = run?.state === 'interrupted' && !queued;
  const [confirming, setConfirming] = useState(false);
  async function resume() {
    if (await change('/api/resume', {repo: row.repo}, `${row.repo} queued to resume from ${start}.`)) close();
  }
  return <Dialog open onOpenChange={open => {if (!open) close();}}>
    <Dialog.Popup width="large">
      <Dialog.Header>
        <Dialog.Title>Run activity for {row.repo}</Dialog.Title>
        <Dialog.Description>{row.running ? 'This run is active now.' : queued ? 'Waiting for the scanner to pick it up.' : 'This run is not currently active.'}</Dialog.Description>
      </Dialog.Header>
      <Dialog.Body><div className="stack" aria-live="polite">
        {queued && !run && <BodyShort><span className="working"><span className="spinner" aria-hidden="true"/>Waiting in the scanner queue</span></BodyShort>}
        {run?.started_at && <BodyShort size="small" className="muted">Started <Timestamp value={run.started_at}/></BodyShort>}
        {run && stages.length > 0 ? <>
          <WorkingStepper aria-label="Scan stages" orientation="vertical" activeStep={activeStep}>
            {stages.map(stage => {
              const running = stage.state === 'running' && run.running;
              const interrupted = stage.state === 'running' && !run.running;
              const failed = stage.state === 'failed';
              return <WorkingStepper.Step key={stage.key || 'prepare'} interactive={false} completed={stage.state === 'done'}
                working={running}>
                <span className={`run-stage${failed ? ' is-failed' : ''}${interrupted ? ' is-interrupted' : ''}`}>
                  <span className="run-stage-name">{stage.name}</span>
                  <small className="run-stage-meta">
                    <span>{running ? 'Running' : failed ? 'Failed' : interrupted ? 'Interrupted' : 'Completed'}</span>
                    {!running && !interrupted && stage.ts && <> · <Timestamp value={stage.ts}/></>}
                  </small>
                </span>
              </WorkingStepper.Step>;
            })}
          </WorkingStepper>
        </> : <BodyShort>No scan stage has been recorded for this target yet. Start it with Run now, or wait for the scanner.</BodyShort>}
        {confirming && canResume && <BodyShort>Resume {row.repo} from {start}? The scanner uses the phases saved for this target.</BodyShort>}
      </div></Dialog.Body>
      {canResume && <Dialog.Footer>
        {confirming ? <>
          <Button variant="secondary" disabled={busy} onClick={() => setConfirming(false)}>Cancel</Button>
          <Button loading={busy} disabled={busy} onClick={resume}>Resume run</Button>
        </> : <Button disabled={busy} onClick={() => setConfirming(true)}>
          {run.phase ? `Resume from phase ${run.phase}` : 'Resume interrupted run'}
        </Button>}
      </Dialog.Footer>}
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

const findingFilterValues = new Set(['active', 'all', ...reviewOrder, ...Object.keys(findingStates)]);

function Records({ data, busy, change, request, message, notify }) {
  const defaultSort = [{columnId: findingsPage ? 'created_at' : 'repo', direction: findingsPage ? 'desc' : 'asc'}];
  const [view, setView] = useListQuery();
  const query = view.q || '';
  const filter = findingFilterValues.has(view.filter) ? view.filter : 'active';
  const page = view.page || 1;
  const sortOrder = sortFromParam(view.sort) || defaultSort;
  const [expanded, setExpanded] = useState([]);
  const [target, setTarget] = useState('');
  const [editing, setEditing] = useState(null);
  const [inspecting, setInspecting] = useState(null);
  const [deleting, setDeleting] = useState(null);
  const [deleteAttempt, setDeleteAttempt] = useState(false);
  const [deleteError, setDeleteError] = useState('');
  const [selectedIds, setSelectedIds] = useState([]);
  const [copyFallback, setCopyFallback] = useState(null);
  const [confirm, confirmDialog] = useConfirmDialog();
  const edited = editing && data.projects.find(r => r.repo === editing && r.visibility !== 'Unlisted');
  const inspected = inspecting && data.projects.find(r => r.repo === inspecting);
  const removedRow = deleting && data.projects.find(r => r.repo === deleting);
  const serviceDown = ['offline', 'unavailable'].includes(data.stages?.service);
  useEffect(() => {if (deleting && deleteAttempt && message?.error) setDeleteError(message.text);}, [deleting, deleteAttempt, message]);
  useEffect(() => {
    if (findingsPage && view.project && !view.q) setView({q: view.project, project: null});
  }, [findingsPage, view.project, view.q, setView]);
  function updatePool(repo, action) {
    return change('/api/targets', {repo, action}, action === 'add' ? 'Target is in the project pool.' : 'Target removed. Saved findings were kept.');
  }
  async function resumeInterrupted(row) {
    const start = resumePoint(row.run);
    if (await confirm({title: `Resume ${row.repo}?`, description: `The scanner continues from ${start} with the phases saved for this target.`,
      confirmLabel: 'Resume run'})) {
      change('/api/resume', {repo: row.repo}, `${row.repo} queued to resume from ${start}.`);
    }
  }
  function visibility(row) {
    change('/api/visibility', {repo: row.repo, public: row.visibility === 'Private'}, 'Project visibility saved.');
  }
  function autosubmit(row) {
    change('/api/report-stages', {repo: row.repo, field: 'submit_advisories', value: !row.autosubmit},
      'Autosubmit setting saved.');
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
    {id: 'title', header: 'Finding', isRowHeader: true, width: {defaultValue: 340, grow: 3}, bodyCell: r => <span className="cell-stack"><strong>{r.title}</strong><small>{r.id}{r.cross_repo ? ' · Cross-repo' : ''}</small></span>},
    {id: 'repo', header: 'Project', width: {defaultValue: 240, grow: 1}},
    {id: 'state', header: 'Scan result', width: {defaultValue: 128, autoResizeOnce: true, resizeMin: 96, resizeMax: 160}, bodyCell: r => <StatusTag value={r.state} label={findingStates[r.state] || r.state}/>},
    {id: 'severity', header: 'Severity', width: {defaultValue: 110, autoResizeOnce: true, resizeMin: 96, resizeMax: 140}, bodyCell: r => ratingTag(r.severity, severityTones)},
    {id: 'confidence', header: 'Confidence', width: {defaultValue: 130, autoResizeOnce: true, resizeMin: 104, resizeMax: 160}, bodyCell: r => ratingTag(r.confidence, confidenceTones)},
    {id: 'review', header: 'GitHub', width: {defaultValue: 160, autoResizeOnce: true, resizeMin: 120, resizeMax: 200}, bodyCell: r => {
      const release = releaseStatus(r);
      return <StatusTag value={r.review} label={release.label} tone={release.tone}/>;
    }},
    {id: 'created_at', header: 'Created', align: 'right', width: {defaultValue: 168, autoResizeOnce: true, resizeMin: 140, resizeMax: 220},
      bodyCell: r => r.created_at ? <Timestamp value={r.created_at}/> : 'Unknown'},
  ] : [
    {id: 'repo', header: 'Project', isRowHeader: true, width: {defaultValue: 280, grow: 1}, bodyCell: r => <Link href={'/findings.html?project=' + encodeURIComponent(r.repo)}>{r.repo}</Link>},
    {id: 'visibility', header: 'Public listing', width: {defaultValue: 136, resizeMin: 120, resizeMax: 180},
      bodyCell: r => r.visibility === 'Unlisted' ? 'Removed'
      : <Switch className="visibility-switch" size="small" checked={r.visibility === 'Public'} disabled={busy} onChange={() => visibility(r)}>{r.visibility}</Switch>},
    {id: 'autosubmit', header: 'Autosubmit advisory', width: {defaultValue: 192, resizeMin: 170, resizeMax: 250},
      bodyCell: r => r.visibility === 'Unlisted' ? <span className="muted">Removed</span>
        : r.autosubmit === null ? <span className="muted">Unavailable</span>
        : <Switch className="visibility-switch" size="small" checked={r.autosubmit} disabled={busy}
            aria-label={`Autosubmit advisory for ${r.repo}`} onChange={() => autosubmit(r)}>{r.autosubmit ? 'On' : 'Off'}</Switch>},
    {id: 'count', header: 'Findings', align: 'right', width: {defaultValue: 104, resizeMin: 88, resizeMax: 140},
      bodyCell: r => <Link href={'/findings.html?project=' + encodeURIComponent(r.repo)}>{r.count}</Link>},
    {id: 'running', header: 'Activity', width: {defaultValue: 220, resizeMin: 180, resizeMax: 280},
      bodyCell: r => <Activity row={r} queued={data.queued?.includes(r.repo)} onOpen={() => setInspecting(r.repo)}/>},
    {id: 'spend', header: 'Est. spend', align: 'right', width: {defaultValue: 120, resizeMin: 104, resizeMax: 160},
      bodyCell: r => Number.isFinite(r.spend) ? formatUsd(r.spend) : '—'},
    {id: 'actions', header: 'Actions', align: 'right', width: {defaultValue: 220, resizeMin: 180, resizeMax: 280}, bodyCell: r => {
      const removed = r.visibility === 'Unlisted';
      return <div className="table-actions target-actions">
        {removed ? <Button size="small" variant="secondary" disabled={busy} onClick={() => updatePool(r.repo, 'add')}>Restore target</Button>
          : <Button size="small" variant="secondary" disabled={busy || r.running || data.queued?.includes(r.repo) || serviceDown}
            onClick={async () => {
              if (await confirm({title: `Start ${r.repo} now?`, description: 'It runs alongside any active scan and uses its saved phases and model.',
                confirmLabel: 'Run now'})) change('/api/run', {repo: r.repo}, `${r.repo} starting now. It runs alongside any active scan.`);
            }}>Run now</Button>}
        <ActionMenu size="small">
          <ActionMenu.Trigger>
            <Button size="small" variant="tertiary" disabled={busy} data-disable-keyboard-nav="true"
              aria-label={`More actions for ${r.repo}`} icon={<MenuElipsisVerticalIcon aria-hidden/>}/>
          </ActionMenu.Trigger>
          <ActionMenu.Content align="end">
            {(r.run || r.running || data.queued?.includes(r.repo)) && <ActionMenu.Item onSelect={() => setInspecting(r.repo)}>Run details</ActionMenu.Item>}
            {removed ? <ActionMenu.Item variant="danger" onSelect={() => startDelete(r.repo)}>Delete permanently</ActionMenu.Item> : <>
              {r.run?.state === 'interrupted' && !data.queued?.includes(r.repo) && <ActionMenu.Item onSelect={() => resumeInterrupted(r)}>Resume interrupted run</ActionMenu.Item>}
              <ActionMenu.Item onSelect={() => setEditing(r.repo)}>Overrides</ActionMenu.Item>
              <ActionMenu.Item variant="danger" onSelect={async () => {
                if (await confirm({title: `Remove ${r.repo}?`, description: 'Saved findings and settings are kept. You can restore the target later.',
                  confirmLabel: 'Remove target', danger: true})) updatePool(r.repo, 'remove');
              }}>Remove</ActionMenu.Item>
            </>}
          </ActionMenu.Content>
        </ActionMenu>
      </div>;
    }},
  ];
  const gridColumns = columns.map(c => ({bodyCell: r => r[c.id], isSortable: c.id !== 'actions', ...c}));
  const search = query.trim().toLowerCase();
  const statusMatches = r => !findingsPage || filter === 'all'
    || (filter === 'active' ? activeFinding(r) : r.review === filter || r.state === filter);
  const rows = (findingsPage ? data.findings : data.projects).filter(r => statusMatches(r) && [r.repo, r.title, r.id, r.severity, r.confidence].some(v => v?.toLowerCase().includes(search)))
    .sort((a, b) => compareGridRows(a, b, sortOrder, sortValues, idFor));
  const selectedSet = new Set(selectedIds);
  const selectedFindings = findingsPage ? rows.filter(r => selectedSet.has(idFor(r))) : [];
  const dismissable = selectedFindings.filter(r => r.review === 'open');
  const restorable = selectedFindings.filter(r => r.review === 'irrelevant');
  const allSelected = findingsPage && rows.length > 0 && selectedFindings.length === rows.length;
  const pages = Math.max(1, Math.ceil(rows.length / 20));
  const current = Math.min(page, pages);
  useEffect(() => {
    if (view.page && view.page !== current) setView({page: current > 1 ? current : null});
  }, [view.page, current, setView]);
  useEffect(() => {
    if (view.filter && !findingFilterValues.has(view.filter)) setView({filter: null});
  }, [view.filter, setView]);
  useEffect(() => {
    const valid = new Set(rows.map(idFor));
    setSelectedIds(ids => ids.some(id => !valid.has(id)) ? ids.filter(id => valid.has(id)) : ids);
  }, [rows]);
  function toggleSelectAll() {
    setSelectedIds(allSelected ? [] : rows.map(idFor));
  }
  async function copySelected() {
    if (!selectedFindings.length) return;
    const text = findingsClipboardText(selectedFindings);
    if (await writeClipboard(text)) {
      notify({text: `Copied ${selectedFindings.length} finding${selectedFindings.length === 1 ? '' : 's'} to the clipboard.`});
    } else {
      setCopyFallback(text);
      notify({error: true, text: 'Automatic clipboard access was blocked. Copy the text from the dialog.'});
    }
  }
  async function reviewSelected(decision) {
    const targets = selectedFindings.filter(r => r.review === (decision === 'irrelevant' ? 'open' : 'irrelevant'));
    if (!targets.length) return;
    const ok = await change('/api/review/batch', {
      items: targets.map(r => ({repo: r.repo, id: r.id})),
      decision,
    }, result => {
      const changed = result.updated?.length || 0;
      const skipped = result.skipped?.length || 0;
      const verb = decision === 'irrelevant' ? 'Dismissed' : 'Restored';
      if (!changed && skipped) return `No findings changed. ${skipped} could not be ${decision === 'irrelevant' ? 'dismissed' : 'restored'}.`;
      return `${verb} ${changed} finding${changed === 1 ? '' : 's'}${skipped ? `; skipped ${skipped} already submitted or unavailable` : ''}.`;
    });
    if (ok) {
      const targetKeys = new Set(targets.map(idFor));
      setSelectedIds(ids => ids.filter(id => !targetKeys.has(id)));
    }
  }
  const label = findingsPage ? 'Findings' : 'Projects';
  const detailsPanel = {expandedRowIds: expanded, onExpandedRowIdsChange: setExpanded, getContent: item => <FindingDetail key={idFor(item)} item={item} busy={busy} change={change} request={request}/>};
  const batchBar = findingsPage && selectedFindings.length > 0 ? <div className="batch-bar" role="region" aria-label="Selected findings">
    <span className="batch-count">{selectedFindings.length} selected</span>
    <Button variant="secondary" onClick={copySelected}>Copy findings</Button>
    {dismissable.length > 0 && <Button variant="secondary" data-color="danger" disabled={busy} onClick={() => reviewSelected('irrelevant')}>Dismiss selected</Button>}
    {restorable.length > 0 && <Button variant="secondary" disabled={busy} onClick={() => reviewSelected('open')}>Restore selected</Button>}
    <span className="finding-actions-spacer"/>
    <Button variant="tertiary" onClick={() => setSelectedIds([])}>Clear selection</Button>
  </div> : null;
  return <>
    {findingsPage && <PatchJobs jobs={data.patch_jobs} query={query} change={change} busy={busy}/>}
    <Panel title={findingsPage ? `${rows.length} findings` : 'Project pool'}
    description={findingsPage ? 'Scan result is the CodeCome outcome after counter-analysis and validation. GitHub is the final step: submit a report, then watch the advisory and pull request. Filters and search stay in the URL so a reload or shared link keeps the same list.' : undefined}
    action={!findingsPage && <SpendTotal amount={data.total_spend_usd}/>}>
    <FilterableGrid label={label} className={findingsPage ? undefined : 'project-grid'} query={query}
      onQueryChange={q => setView({q: q.trim() ? q : null, page: null})} data={rows.slice((current - 1) * 20, current * 20)} columns={gridColumns}
      {...(findingsPage && {selection: {mode: 'multiple', selectedRowIds: selectedIds,
        onSelectedRowIdsChange: setSelectedIds, enableRowSelection: true}, batchBar})}
      filters={findingsPage && <>
        <Select size="small" label="Filter findings" hideLabel value={filter}
          onChange={e => setView({filter: e.target.value === 'active' ? null : e.target.value, page: null})}>
          <option value="active">Active findings</option>
          <option value="all">All statuses</option>
          <optgroup label="GitHub">{reviewOrder.map(key => <option value={key} key={key}>{reviewNames[key]}</option>)}</optgroup>
          <optgroup label="Scan result">{Object.entries(findingStates).map(([key, text]) => <option value={key} key={key}>{text}</option>)}</optgroup>
        </Select>
        <Button size="small" variant="tertiary" disabled={!rows.length} onClick={toggleSelectAll}>
          {allSelected ? 'Deselect all' : `Select all (${rows.length})`}
        </Button>
      </>}
      defaultSettings={gridDefaults(gridColumns)} getRowId={idFor} tableProps={{layout: 'fixed', sorting: {sortOrder,
        onSortOrderChange: value => {
          const next = sortParam(value);
          setView({sort: next === sortParam(defaultSort) ? null : next, page: null});
        }}, ...(findingsPage && {detailsPanel, selectionTrigger: 'control'}), emptyContent: `No matching ${label.toLowerCase()}.`}} />
    {pages > 1 && <Pagination className="findings-pagination" page={current} count={pages} onPageChange={value => setView({page: value > 1 ? value : null})} srHeading={{tag: 'h2', text: 'Record pages'}} />}
    {!findingsPage && serviceDown && <BodyShort size="small" className="muted table-note">The scanner service is not running, so targets cannot be started from here. Start it with: systemctl --user start tokens-4-patches-scan.service</BodyShort>}
    {!findingsPage && <form className="form-row add-target" onSubmit={async e => {e.preventDefault(); if (await updatePool(target.trim(), 'add')) setTarget('');}}>
      <TextField className="grow" label="Add a target" placeholder="owner/repository" description="Enter a repository or GitHub URL. New targets start private; restored targets keep their visibility." value={target} onChange={e => setTarget(e.target.value)} required/>
      <Button type="submit" disabled={busy || !target.trim()}>Add target</Button></form>}
    {edited && <ProjectSettings row={edited} data={data} busy={busy} change={change} close={() => setEditing(null)}/>}
    {inspected && <RunDetails row={inspected} queued={data.queued?.includes(inspected.repo)} busy={busy} change={change} close={() => setInspecting(null)}/>}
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
        </Dialog.Footer>
      </Dialog.Popup>
    </Dialog>}
    {copyFallback !== null && <Dialog open onOpenChange={open => {if (!open) setCopyFallback(null);}}>
      <Dialog.Popup width="large">
        <Dialog.Header>
          <Dialog.Title>Copy findings</Dialog.Title>
          <Dialog.Description>Automatic clipboard access was blocked. Select all of the text below and copy it.</Dialog.Description>
        </Dialog.Header>
        <Dialog.Body>
          <Textarea label="Findings text" readOnly rows={16} value={copyFallback} onFocus={e => e.target.select()}/>
        </Dialog.Body>
        <Dialog.Footer>
          <Button onClick={() => setCopyFallback(null)}>Close</Button>
        </Dialog.Footer>
      </Dialog.Popup>
    </Dialog>}
    {confirmDialog}
    </Panel>
  </>;
}

const rateNames = {core: 'REST core', search: 'Search', code_search: 'Code search', graphql: 'GraphQL'};
const rateOrder = ['core', 'search', 'code_search', 'graphql'];
const planNames = {lite: 'Lite', pro: 'Pro', max: 'Max'};
const planWindows = [['five_hour', '5-hour quota'], ['weekly', 'Weekly quota'], ['monthly_tools', 'Monthly tool calls']];
const goWindows = [['five_hour', '5-hour limit'], ['weekly', 'Weekly limit'], ['monthly', 'Monthly limit']];

function LimitRow({ label, used, total, remaining, percentage, reset, note, title, ariaLabel = label }) {
  const max = Number(total) || 0;
  const value = Number.isFinite(used) ? used : Math.max(0, max - (Number(remaining) || 0));
  const reported = Number.isFinite(Number(percentage)) ? Math.max(0, Math.min(100, Number(percentage))) : null;
  const percent = max ? Math.min(100, (value / max) * 100) : reported || 0;
  const tone = percent >= 90 ? 'danger' : percent >= 70 ? 'warning' : 'info';
  return <div className="limit-row" title={title}>
    <span className="limit-label">{label}</span>
    <div className="limit-progress">
      {(max > 0 || reported !== null) && <ProgressBar size="small" value={max > 0 ? value : reported} valueMax={max > 0 ? max : 100} data-color={tone} aria-label={ariaLabel}/>}
    </div>
    <span className="limit-detail">
      {max > 0 ? `${percent.toFixed(0)}% · ${value.toLocaleString()} / ${max.toLocaleString()}`
        : reported !== null ? `${percent.toFixed(0)}% used` : 'No limit reported'}
      {reset ? <> · resets <Timestamp value={reset}/></> : null}
      {note ? ` · ${note}` : null}
    </span>
  </div>;
}

function Limits({ github, zai, opencodeGo }) {
  const resources = github?.resources && typeof github.resources === 'object' ? github.resources : {};
  const core = resources.core;
  const limits = zai?.limits && typeof zai.limits === 'object' ? zai.limits : {};
  const zaiRows = planWindows.filter(([key]) => limits[key]);
  const hasZai = zaiRows.length > 0 || zai?.error;
  const goLimits = opencodeGo?.limits && typeof opencodeGo.limits === 'object' ? opencodeGo.limits : {};
  const goRows = goWindows.filter(([key]) => goLimits[key]);
  const hasGo = goRows.length > 0 || opencodeGo?.error;
  if (!core && !hasZai && !hasGo) return null;
  const level = zai?.plan?.level;
  const plan = level ? `${planNames[String(level).toLowerCase()] || level} plan` : 'Coding Plan';
  const detail = rateOrder.filter(name => resources[name]).map(name => {
    const item = resources[name];
    return `${rateNames[name]}: ${Number(item.used || 0).toLocaleString()}/${Number(item.limit || 0).toLocaleString()}`;
  }).join(' · ');
  return <section className="limits-groups" aria-label="API limits">
    {core && <section className="limits-group" aria-label="GitHub API limits">
      <div className="limits-heading"><span>GitHub API</span></div>
      <div className="limits-body"><div className="limits-rows">
        <LimitRow label={rateNames.core} used={core.used} total={core.limit} remaining={core.remaining}
          reset={core.reset ? core.reset * 1000 : null} note={github.source === 'live' ? null : 'estimate'}
          ariaLabel="GitHub REST core rate limit"
          title={`${detail}${github.source === 'live' ? '' : ' (estimated)'}`}/>
      </div></div>
    </section>}
    {hasZai && <section className="limits-group" aria-label="Z.AI Coding Plan limits">
      <div className="limits-heading">
        <span>Z.AI Coding Plan</span>
        <small>{plan}{zai.updated_at ? <> · sampled <Timestamp value={zai.updated_at * 1000}/></> : null}</small>
      </div>
      <div className="limits-body">
        {zaiRows.length > 0 && <div className="limits-rows">{zaiRows.map(([key]) => {
          const item = limits[key];
          return <LimitRow key={key} label={item.label} used={item.used} total={item.total}
            remaining={item.remaining} percentage={item.percentage} reset={item.reset} ariaLabel={`Z.AI ${item.label}`}/>;
        })}</div>}
        {zai.error && <BodyShort size="small" role="alert">{zai.error}{zai.source === 'live' ? ' Showing the last successful sample.' : ''}</BodyShort>}
      </div>
    </section>}
    {hasGo && <section className="limits-group" aria-label="OpenCode Go limits">
      <div className="limits-heading">
        <span>OpenCode Go</span>
        <small>{opencodeGo.updated_at ? <>sampled <Timestamp value={opencodeGo.updated_at * 1000}/></> : null}</small>
      </div>
      <div className="limits-body">
        {goRows.length > 0 && <div className="limits-rows">{goRows.map(([key]) => {
          const item = goLimits[key];
          return <LimitRow key={key} label={item.label} percentage={item.percentage}
            reset={item.reset} note={item.status === 'rate-limited' ? 'rate limited' : null}
            ariaLabel={`OpenCode Go ${item.label}`}/>;
        })}</div>}
        {opencodeGo.error && <BodyShort size="small" role="alert">{opencodeGo.error}{opencodeGo.source === 'live' ? ' Showing the last successful sample.' : ''}</BodyShort>}
      </div>
    </section>}
  </section>;
}

function formatBytes(value) {
  let number = Number(value) || 0;
  const units = ['B', 'KB', 'MB', 'GB', 'TB', 'PB'];
  let unit = 0;
  while (number >= 1024 && unit < units.length - 1) {
    number /= 1024;
    unit += 1;
  }
  return `${unit === 0 || number >= 10 ? Math.round(number) : number.toFixed(1)} ${units[unit]}`;
}

function DiskUsage({ disk }) {
  const used = Number(disk?.used), total = Number(disk?.total);
  if (!Number.isFinite(used) || !Number.isFinite(total) || total <= 0) return null;
  const percent = Math.min(100, (used / total) * 100);
  const tone = percent >= 90 ? 'danger' : percent >= 75 ? 'warning' : 'info';
  return <section className="disk-usage" aria-label="Disk usage">
    <div className="limits-heading"><span>Disk</span><small>{formatBytes(disk.free)} free</small></div>
    <div className="limits-body"><div className="limits-rows"><div className="limit-row">
      <span className="limit-label">Data root</span>
      <div className="limit-progress">
        <ProgressBar size="small" value={used} valueMax={total} data-color={tone} aria-label="Data root disk usage"/>
      </div>
      <span className="limit-detail">{percent.toFixed(0)}% · {formatBytes(used)} of {formatBytes(total)}</span>
    </div></div></div>
  </section>;
}

function GithubSettings({ saved, preview, change, busy }) {
  const [value, setValue] = useState('');
  const [confirm, confirmDialog] = useConfirmDialog();
  async function save(event) {
    event.preventDefault();
    if (await change('/api/github-token', {token: value.trim()}, 'GitHub token saved.')) setValue('');
  }
  return <Panel title="GitHub access" description={saved ? `Saved token: ${preview}. Used by the patch worker.` : 'Save a token for the patch worker to access private advisories.'}>
    <form className="form-row" onSubmit={save}><TextField type="password" autoComplete="new-password" label={saved ? 'Replacement GitHub token' : 'GitHub token'} value={value} onChange={e => setValue(e.target.value)} />
      <Button disabled={busy || !value.trim()} type="submit">Save token</Button>
      {saved && <Button type="button" variant="tertiary" disabled={busy} onClick={async () => {
        if (await confirm({title: 'Remove the saved GitHub token?', description: 'The patch worker falls back to GITHUB_TOKEN from its environment, if one is set.',
          confirmLabel: 'Remove token', danger: true})) change('/api/github-token', {token: null}, 'GitHub token removed.');
      }}>Remove token</Button>}
    </form>
    {confirmDialog}
  </Panel>;
}

function Desk() {
  const [password, setPassword] = useState('');
  const [data, setData] = useState(null);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState(null);
  const latest = useRef(null);
  latest.current = data;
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
    // Model pickers already hold the new value locally. Re-fetching the whole
    // inventory for those autosaves makes the page flash and lose its place.
    const quiet = path === '/api/scan-model' || path === '/api/patch-model'
      || (path === '/api/report-stages' && body?.field === 'phase_model');
    if (!quiet) { setBusy(true); setMessage(null); }
    try {
      const result = path && await request(path, body);
      if (quiet) return true;
      setData(await request('/api/inventory'));
      if (path === '/api/submission/send' && !['submitted', 'blocked'].includes(result.status)) throw Error(result.status === 'uncertain' ? 'Outcome unknown. Check GitHub before reconciling.' : `GitHub rejected the submission (HTTP ${result.code}).`);
      if (path === '/api/submission/send' && result.status === 'blocked') setMessage({text: blockedNames[result.reason] || 'Submission blocked. Check the finding for guidance.'});
      else if (success) setMessage({text: typeof success === 'function' ? success(result) : success});
      return true;
    } catch (error) {setMessage({error: true, text: error.message}); return false;}
    finally {if (!quiet) setBusy(false);}
  }
  useEffect(() => {if (storedToken()) refresh();}, []);
  useEffect(() => {
    if (!data || busy) return;
    let stopped = false;
    let timer = null;
    let controller = null;
    function running(current) {
      return Boolean(current && (current.queued?.length || current.projects?.some(project => project.running)
        || current.patch_jobs?.some(job => activePatch.has(job.status))));
    }
    function schedule(current) {
      timer = setTimeout(poll, running(current) ? 5000 : 30000);
    }
    async function poll() {
      if (stopped) return;
      controller = new AbortController();
      let current = latest.current;
      try {
        current = await request('/api/inventory', undefined, controller.signal);
        if (!stopped) setData(current);
      } catch (error) {
        if (error.name !== 'AbortError') setMessage({error: true, text: error.message});
      } finally {
        controller = null;
        if (!stopped) schedule(current);
      }
    }
    const onVisible = () => {
      if (document.visibilityState !== 'visible' || controller) return;
      clearTimeout(timer);
      poll();
    };
    schedule(data);
    document.addEventListener('visibilitychange', onVisible);
    return () => {
      stopped = true;
      clearTimeout(timer);
      controller?.abort();
      document.removeEventListener('visibilitychange', onVisible);
    };
  }, [busy, Boolean(data)]);
  function unlock(event) {
    event.preventDefault(); rememberToken(password.trim()); setPassword(''); refresh();
  }
  return <Shell area={findingsPage ? 'findings' : 'admin'}>
    <PageIntro title={title} description={findingsPage ? 'Review saved findings, submissions and patch progress.' : 'Manage targets, visibility and access to private advisories.'}/>
    <Notice message={message}/>
    {!data ? <form className="stack sign-in" onSubmit={unlock}><TextField label="Admin token" type="password" autoComplete="current-password" value={password} onChange={e => setPassword(e.target.value)}/><div><Button loading={busy} disabled={!password || busy} type="submit">Unlock dashboard</Button></div></form>
      : <ModelCatalogProvider request={request} policy={data.model_policy}><Records data={data} change={refresh} request={request} busy={busy} message={message} notify={setMessage}/>{!findingsPage && <ExpansionCard className="settings-accordion" aria-label="Settings">
        <ExpansionCard.Header>
          <ExpansionCard.Title>Settings</ExpansionCard.Title>
        </ExpansionCard.Header>
        <ExpansionCard.Content>
            <BodyShort className="muted settings-summary">Allowed providers, fallback models, default models, entrypoint keys, scanner stages and GitHub access. Set once and leave.</BodyShort>
            {data.stages && <Panel title="Default models"><ModelCatalogStatus/>
              <ModelForm saved={data.stages.base_saved_models || data.stages.base_saved} change={refresh} endpoint="/api/scan-model" label="Default models"
                description={`Tried in order for every scan phase without its own models and for the patch worker unless a target saves a patch model. Leave blank to use the built-in default: ${data.stages.base_default}.`}/></Panel>}
            <Panel title="Provider access"><ModelPolicySettings saved={data.model_policy} change={refresh}/></Panel>
            <details className="settings-toggle provider-keys-toggle">
              <summary>Entrypoint keys</summary>
              <BodyShort className="muted provider-keys-intro">OpenRouter, the Z.AI Coding Plan and OpenCode Go. A key from the environment or <code>.env</code> wins; keys saved here live in the app database and are only read by the scanner and patch worker.</BodyShort>
              <ProviderKeys items={data.providers} billing={data.provider_billing} change={refresh}/>
            </details>
            <Panel title="Scanner stages"><StageCards profile={data.stages} busy={busy} change={refresh}/></Panel>
            <GithubSettings saved={data.github_token_saved} preview={data.github_token_preview} change={refresh} busy={busy}/>
        </ExpansionCard.Content>
      </ExpansionCard>}{!findingsPage && <section className="limits-footer" aria-label="Usage and disk">
        <Limits github={data.github_rate} zai={data.zai_usage} opencodeGo={data.opencode_go_usage}/>
        <DiskUsage disk={data.disk}/>
      </section>}</ModelCatalogProvider>}
  </Shell>;
}
createRoot(document.getElementById('root')).render(<Desk/>);
