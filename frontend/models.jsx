import React, { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from 'react';
import { BodyShort, Button, Checkbox, Heading, Popover, Select, TextField } from '@navikt/ds-react';
import { Timestamp, useConfirmDialog } from './shared';
import { AutosaveStatus, useAutosave } from './autosave.jsx';
import './winnow-combobox.css';
import './winnow-combobox.js';

// An entrypoint is the outermost account or subscription: OpenRouter itself,
// the Z.AI Coding Plan, or OpenCode Go.  "Provider" is left for the upstream
// author inside an OpenRouter model id such as ``z-ai/glm-5.3-flash``.
export const entrypoints = [
  {id: 'openrouter', label: 'OpenRouter', env: 'OPENROUTER_API_KEY', placeholder: 'author/model'},
  {id: 'zai-coding-plan', label: 'Z.AI Coding Plan', env: 'ZAI_API_KEY', placeholder: 'glm-5.4'},
  {id: 'opencode-go', label: 'OpenCode Go', env: 'OPENCODE_API_KEY', placeholder: 'deepseek-v4.1-flash'},
];
// Compatibility for older imports.
export const providers = entrypoints;
// Published plans for the automatic subscription estimate. The backend owns
// the prices; these labels only make the picker readable.
export const billingPlans = {
  'zai-coding-plan': [
    {value: 'lite', label: 'Lite · $18/month'},
    {value: 'pro', label: 'Pro · $80/month'},
    {value: 'max', label: 'Max · $168/month'},
  ],
  'opencode-go': [
    {value: 'go', label: 'Go · $10/month'},
    {value: 'plus', label: 'Go Plus · $40/month'},
    {value: 'teams', label: 'Go Teams · $20/member/month'},
  ],
};
const DEFAULT_ENTRYPOINT = entrypoints[0].id;
const POLL_MS = 5000;
// Give up polling a list that stays empty without the cache changing.
const MAX_QUIET_POLLS = 60;
const EMPTY = {models: []};
const ENV_FILE = '${XDG_CONFIG_HOME:-$HOME/.config}/tokens-4-patches/.env';
const ALL_PROVIDERS = entrypoints.map(item => item.id);

const CatalogContext = createContext({
  entries: {}, catalog: {providers: {}}, error: '', check: async () => {},
  allowedProviders: ALL_PROVIDERS, policy: {allowed_providers: ALL_PROVIDERS, fallback_models: []},
});

/** Split ``entrypoint/model``.  Anything else is a bare OpenRouter slug. */
export function splitModel(value) {
  const model = String(value || '');
  const entrypoint = entrypoints.find(item => model.startsWith(`${item.id}/`));
  return entrypoint ? {entrypoint: entrypoint.id, model: model.slice(entrypoint.id.length + 1)}
    : {entrypoint: DEFAULT_ENTRYPOINT, model};
}

export const joinModel = (entrypoint, model) => model ? `${entrypoint}/${model}` : '';

/** Normalize one saved model or an ordered list. */
export function modelChain(value) {
  const values = Array.isArray(value) ? value : value ? [value] : [];
  return [...new Set(values.map(item => String(item || '').trim()).filter(Boolean))];
}

export function ModelCatalogProvider({request, policy, children}) {
  const [catalog, setCatalog] = useState({providers: {}}), [error, setError] = useState('');
  const loadedAt = useRef(0), quietPolls = useRef(0), signature = useRef(''), pending = useRef(false);
  const requestRef = useRef(request);
  requestRef.current = request;  // load once per mount, however often the desk re-renders
  const load = useCallback(async signal => {
    try {
      const result = await requestRef.current('/api/models', undefined, signal);
      if (signal?.aborted) return;
      const next = JSON.stringify(result.providers && Object.fromEntries(Object.entries(result.providers).map(([id, entry]) =>
        [id, [entry.fetched_at, entry.models.length]])));
      quietPolls.current = next === signature.current ? quietPolls.current + 1 : 0;
      signature.current = next;
      loadedAt.current = Date.now();
      setCatalog(result); setError('');
    } catch (e) {
      if (!signal?.aborted) setError(e.message);
    }
  }, []);
  useEffect(() => {
    const controller = new AbortController();
    load(controller.signal);
    // The scanner service fills the cache; poll only while a list is still missing.
    const timer = setInterval(() => {if (pending.current && quietPolls.current < MAX_QUIET_POLLS) load(controller.signal);}, POLL_MS);
    const onVisible = () => {
      if (document.visibilityState === 'visible' && Date.now() - loadedAt.current > 60 * 60 * 1000) load(controller.signal);
    };
    document.addEventListener('visibilitychange', onVisible);
    return () => {controller.abort(); clearInterval(timer); document.removeEventListener('visibilitychange', onVisible);};
  }, [load]);
  useEffect(() => {
    // Until the scanner service writes its cache there is nothing to show, so keep asking.
    const entries = Object.values(catalog.providers || {});
    pending.current = !entries.length || entries.some(entry => !entry.models.length && !entry.error && !entry.waiting_for_key);
  }, [catalog]);
  const entries = useMemo(() => Object.fromEntries(Object.entries(catalog.providers || {}).map(([id, entry]) => [id, entry])), [catalog]);
  const allowedProviders = useMemo(() => {
    const allowed = policy?.allowed_providers;
    return Array.isArray(allowed) ? allowed : ALL_PROVIDERS;
  }, [policy]);
  const value = useMemo(() => ({
    entries, catalog, error, check: () => load(), allowedProviders, policy: policy || {allowed_providers: allowedProviders, fallback_models: []},
  }), [entries, catalog, error, load, allowedProviders, policy]);
  return <CatalogContext.Provider value={value}>{children}</CatalogContext.Provider>;
}

export const useModelCatalog = () => useContext(CatalogContext);

function optionLabel(entrypoint, model) {
  return model.name && model.name !== model.id ? model.name : model.id;
}

function buildOptions(entries, allowedProviders = ALL_PROVIDERS, subscriptionOnly = false) {
  const allowed = new Set(allowedProviders);
  return entrypoints
    .filter(entrypoint => allowed.has(entrypoint.id) && (!subscriptionOnly || entrypoint.id !== 'openrouter'))
    .flatMap(entrypoint => (entries[entrypoint.id]?.models || []).map(model => ({
      value: `${entrypoint.id}/${model.id}`,
      label: optionLabel(entrypoint, model),
      chipLabel: `${entrypoint.id} · ${optionLabel(entrypoint, model)}`,
      group: entrypoint.label,
      description: model.id,
      keywords: `${entrypoint.label} ${entrypoint.id} ${model.id} ${model.name || ''}`,
    })));
}

export function ModelCatalogStatus() {
  const {catalog, error} = useModelCatalog();
  const button = useRef(null);
  const [open, setOpen] = useState(false);
  const rows = entrypoints.flatMap(entrypoint => {
    const entry = catalog.providers?.[entrypoint.id];
    if (!entry) return [];
    if (entry.models.length) return [{
      id: entrypoint.id, label: entrypoint.label, count: entry.models.length,
      text: `${entry.models.length.toLocaleString()} models`,
      detail: entry.error ? 'refresh failed; retrying automatically' : <Timestamp value={entry.fetched_at}/>,
    }];
    if (entry.waiting_for_key) return [{id: entrypoint.id, label: entrypoint.label, text: 'Waiting for an API key'}];
    if (entry.error) return [{id: entrypoint.id, label: entrypoint.label, text: entry.error}];
    return [{id: entrypoint.id, label: entrypoint.label, text: 'Waiting for the scanner service to load models'}];
  });
  const total = rows.reduce((sum, row) => sum + (row.count || 0), 0);
  const summary = error ? 'Model lists · unavailable'
    : total ? `Model lists · ${total.toLocaleString()} models`
    : rows.length ? 'Model lists · loading' : 'Model lists';
  return <>
    <div className="model-catalog-status">
      <Button ref={button} type="button" variant="tertiary" size="small" aria-expanded={open}
        onClick={() => setOpen(value => !value)}>{summary}</Button>
    </div>
    <Popover open={open} onClose={() => setOpen(false)} anchorEl={button.current} placement="bottom-start">
      <Popover.Content className="model-catalog-popover">
        {error && <BodyShort size="small" role="alert">Model lists are unavailable: {error} You can still type an entrypoint/model ID.</BodyShort>}
        {!error && (rows.length ? <>
          <ul className="model-catalog-list">
            {rows.map(row => <li key={row.id}>
              <strong>{row.label}</strong>
              <span>{row.text}{row.detail ? <> · {row.detail}</> : null}</span>
            </li>)}
          </ul>
          <BodyShort size="small" className="muted">The scanner service refreshes these lists about once a day.</BodyShort>
        </> : <BodyShort size="small">No model lists yet. The scanner service loads them when it runs; you can still type an entrypoint/model ID.</BodyShort>)}
      </Popover.Content>
    </Popover>
  </>;
}

function createdOption(text, allowedProviders = ALL_PROVIDERS, subscriptionOnly = false) {
  const value = String(text || '').trim();
  if (!value) return false;
  const allowed = new Set(allowedProviders);
  const permit = entrypoint => allowed.has(entrypoint.id) && (!subscriptionOnly || entrypoint.id !== 'openrouter');
  const known = entrypoints.find(entrypoint => value === entrypoint.id || value.startsWith(`${entrypoint.id}/`));
  if (known && value.slice(known.id.length + 1)) {
    if (!permit(known)) return false;
    return {value, label: value, chipLabel: `${known.id} · ${value.slice(known.id.length + 1)}`,
      group: known.label, description: value.slice(known.id.length + 1)};
  }
  if (value.includes('/')) {
    // An OpenRouter id such as ``deepseek/deepseek-v4.1-flash-1017``.
    const fallback = entrypoints.find(entrypoint => entrypoint.id === DEFAULT_ENTRYPOINT);
    if (!fallback || !permit(fallback)) return false;
    return {value: `${DEFAULT_ENTRYPOINT}/${value}`, label: value, chipLabel: `${DEFAULT_ENTRYPOINT} · ${value}`,
      group: entrypoints[0].label, description: value};
  }
  return false;
}

/**
 * Ordered model chain.  Winnow keeps the selection order: initial values keep
 * their order and newly selected models append.  Removing and re-adding a chip
 * is how a priority is changed today.
 */
export function ModelPicker({value, onChange, label, description, className = '', showChain = true, subscriptionOnly = false, allowedProviders: allowedOverride, ...props}) {
  const {entries, allowedProviders: contextAllowed} = useModelCatalog();
  const allowedProviders = allowedOverride || contextAllowed;
  const values = useMemo(() => modelChain(value), [value]);
  const field = useRef(null);
  const syncing = useRef(false);
  const allowedKey = allowedProviders.join(',');
  const options = useMemo(() => buildOptions(entries, allowedProviders, subscriptionOnly),
    [entries, allowedKey, subscriptionOnly]);
  const change = useRef(onChange);
  change.current = onChange;

  useEffect(() => {
    const el = field.current;
    if (!el) return;
    el.setAttribute('multiple', '');
    el.setAttribute('allow-add-new', '');
    el.setAttribute('clearable', 'false');
    el.setAttribute('filter', 'fuzzy');
    if (description) el.setAttribute('description', description);
    else el.removeAttribute('description');
    el.strings = {
      loading: 'Loading models…',
      noResults: 'No matching models',
      add: query => `Use “${query}”`,
      remove: name => `Remove ${name}`,
      selectedCount: count => `${count} selected`,
    };
    el.createValue = query => createdOption(query, allowedProviders, subscriptionOnly);
    el.options = options;
    const handler = event => {
      if (syncing.current) return;
      const next = event.detail?.values;
      if (Array.isArray(next)) change.current(next);
    };
    el.addEventListener('change', handler);
    return () => el.removeEventListener('change', handler);
  }, [options, description, allowedKey, subscriptionOnly]);

  useEffect(() => {
    const el = field.current;
    if (!el) return;
    if (JSON.stringify(el.values || []) === JSON.stringify(values)) return;
    syncing.current = true;
    el.value = values;
    syncing.current = false;
  }, [values]);

  return <div className={`model-picker ${className}`} {...props}>
    <winnow-combobox ref={field} label={label} placeholder="Search models, or type entrypoint/model"/>
    {showChain && values.length > 1 && <BodyShort size="small" className="model-chain-order">
      Tried in order: {values.map((model, index) => <React.Fragment key={model}>{index ? ' → ' : ''}{model}</React.Fragment>)}
    </BodyShort>}
  </div>;
}

function validKey(value) {
  const key = String(value || '').trim();
  return key.length >= 8 && key.length <= 512 && !/[\s]/.test(key);
}

function KeyForm({ entrypoint, saved, change }) {
  const [draft, setDraft] = useState('');
  const [confirm, confirmDialog] = useConfirmDialog();
  const key = draft.trim();
  const status = useAutosave(key, '', value => change('/api/provider-keys', {provider: entrypoint.id, key: value}, null), {
    delay: 1200,
    shouldSave: validKey,
    onSaved: () => setDraft(''),
  });
  async function remove() {
    if (await change('/api/provider-keys', {provider: entrypoint.id, key: null}, `${entrypoint.label} key removed.`)) {
      setDraft('');
    }
  }
  return <div className="provider-key-field">
    <TextField type="password" autoComplete="new-password"
      label={saved ? 'Replacement key' : 'API key'}
      description={`Used by the scanner and patch worker for ${entrypoint.label}. Saved automatically.`}
      value={draft} onChange={event => setDraft(event.target.value)}/>
    {draft && !validKey(draft) && <BodyShort size="small" role="alert">A key is 8 to 512 characters without spaces.</BodyShort>}
    <div className="provider-key-actions">
      <AutosaveStatus status={status}/>
      {saved && <Button type="button" variant="tertiary" onClick={async () => {
        if (await confirm({title: `Remove the saved ${entrypoint.label} key?`,
          description: 'The scanner and patch worker fall back to the environment or .env value, if one is set.',
          confirmLabel: 'Remove key', danger: true})) remove();
      }}>Remove saved key</Button>}
    </div>
    {confirmDialog}
  </div>;
}

function BillingForm({entrypoint, plan = {}, change}) {
  const options = billingPlans[entrypoint.id] || [];
  const saved = plan.plan || options[0]?.value || '';
  const [value, setValue] = useState(saved);
  useEffect(() => setValue(saved), [saved]);
  const status = useAutosave(value, saved, next => change('/api/provider-billing', {
    provider: entrypoint.id,
    plan: next,
  }, null), {shouldSave: next => options.some(option => option.value === next)});
  const selected = options.find(option => option.value === value);
  const detected = plan.detected_plan && plan.detected_plan !== saved
    ? options.find(option => option.value === plan.detected_plan) : null;
  return <div className="provider-key-field">
    <div className="autosave-heading">
      <Heading level="4" size="xsmall">Subscription estimate</Heading>
      <AutosaveStatus status={status}/>
    </div>
    <Select label="Plan" value={value} onChange={event => setValue(event.target.value)}
      description={`About $${Number(plan.monthly_price_usd || 0).toFixed(2)}/month. Cost per token follows this plan's published allowance and the recorded input, cache and output mix.`}>
      {options.map(option => <option key={option.value} value={option.value}>{option.label}</option>)}
    </Select>
    {detected && <BodyShort size="small" className="muted">
      The provider API reports {detected.label}. Saving a plan here keeps your choice until you change it.
    </BodyShort>}
    {selected && <BodyShort size="small" className="muted">
      {entrypoint.id === 'zai-coding-plan'
        ? 'Z.AI meters credits from input, cached input and output tokens; off-peak use costs half.'
        : 'OpenCode Go meters the model\'s list-price usage against the plan allowance.'}
    </BodyShort>}
  </div>;
}

export function ModelPolicySettings({saved, change}) {
  const savedAllowed = useMemo(() => {
    const allowed = Array.isArray(saved?.allowed_providers) ? saved.allowed_providers : ALL_PROVIDERS;
    return entrypoints.map(entrypoint => entrypoint.id).filter(id => allowed.includes(id));
  }, [saved?.allowed_providers?.join(',')]);
  const savedFallback = useMemo(() => modelChain(saved?.fallback_models), [JSON.stringify(saved?.fallback_models || [])]);
  const [allowed, setAllowed] = useState(savedAllowed);
  const [fallback, setFallback] = useState(savedFallback);
  useEffect(() => {setAllowed(savedAllowed);}, [savedAllowed]);
  useEffect(() => {setFallback(savedFallback);}, [savedFallback]);
  const initial = useMemo(() => ({allowed_providers: savedAllowed, fallback_models: savedFallback}),
    [savedAllowed, savedFallback]);
  const current = useMemo(() => ({allowed_providers: allowed, fallback_models: fallback}), [allowed, fallback]);
  const status = useAutosave(current, initial, value => change('/api/model-policy', value, null));
  function toggle(providerId, checked) {
    const next = checked
      ? entrypoints.map(entrypoint => entrypoint.id).filter(id => id === providerId || allowed.includes(id))
      : allowed.filter(id => id !== providerId);
    setAllowed(next);
    if (!checked) setFallback(fallback.filter(model => splitModel(model).entrypoint !== providerId));
  }
  return <div className="model-policy-settings stack">
    <div className="provider-policy-list">{entrypoints.map(entrypoint =>
      <Checkbox key={entrypoint.id} checked={allowed.includes(entrypoint.id)}
        onChange={event => toggle(entrypoint.id, event.target.checked)}
        description={entrypoint.id === 'openrouter'
          ? 'Pay-as-you-go API tokens. Never used as a fallback.'
          : 'Subscription plan models. Can be selected and used as fallback.'}>
        {entrypoint.label}
      </Checkbox>)}</div>
    <ModelPicker label="Fallback models" subscriptionOnly allowedProviders={allowed} value={fallback} onChange={setFallback}
      description="Tried in order when the selected model fails. Only allowed subscription entrypoints are eligible; pay-as-you-go OpenRouter is never used as a fallback."/>
    <AutosaveStatus status={status}/>
  </div>;
}

export function ProviderKeys({items = [], billing = {}, change}) {
  const {catalog} = useModelCatalog();
  const statuses = entrypoints.map(entrypoint => ({...entrypoint,
    ...(items.find(item => item.id === entrypoint.id) || {source: 'missing', configured: false, preview: null})}));
  return <div className="provider-key-list">{statuses.map(entrypoint => {
    const fromEnv = entrypoint.source === 'environment';
    const saved = entrypoint.source === 'database';
    const configured = entrypoint.source !== 'missing';
    const catalogEntry = catalog.providers?.[entrypoint.id];
    const hasBilling = entrypoint.id !== 'openrouter';
    const hasBody = !fromEnv || hasBilling;
    return <section className="provider-key" key={entrypoint.id}>
      <div className="provider-key-heading">
        <Heading level="3" size="xsmall">{entrypoint.label}</Heading>
        <BodyShort size="small" className="muted">
          {fromEnv ? `From environment variable ${entrypoint.env}`
            : saved ? `Saved in the dashboard${entrypoint.preview ? ` (${entrypoint.preview})` : ''}`
            : configured ? 'Configured'
            : `No key. Use ${entrypoint.env} or save one here.`}
          {catalogEntry?.key_configured === false && !configured ? ' The scanner has not seen a key yet.' : ''}
        </BodyShort>
      </div>
      {hasBody && <div className={`provider-key-body${hasBilling ? '' : ' is-single'}`}>
        {!fromEnv && <KeyForm entrypoint={entrypoint} saved={saved} change={change}/>}
        {hasBilling && <BillingForm entrypoint={entrypoint} plan={billing[entrypoint.id]} change={change}/>}
      </div>}
    </section>;
  })}</div>;
}
