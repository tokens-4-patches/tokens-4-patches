import React, { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from 'react';
import { BodyShort, Button, Heading, TextField } from '@navikt/ds-react';
import { Timestamp } from './shared';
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
const DEFAULT_ENTRYPOINT = entrypoints[0].id;
const POLL_MS = 5000;
// Give up polling a list that stays empty without the cache changing.
const MAX_QUIET_POLLS = 60;
const EMPTY = {models: []};
const ENV_FILE = '${XDG_CONFIG_HOME:-$HOME/.config}/tokens-4-patches/.env';

const CatalogContext = createContext({entries: {}, catalog: {providers: {}}, error: '', check: async () => {}});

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

export function ModelCatalogProvider({request, children}) {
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
  const value = useMemo(() => ({entries, catalog, error, check: () => load()}), [entries, catalog, error, load]);
  return <CatalogContext.Provider value={value}>{children}</CatalogContext.Provider>;
}

export const useModelCatalog = () => useContext(CatalogContext);

function optionLabel(entrypoint, model) {
  return model.name && model.name !== model.id ? model.name : model.id;
}

function buildOptions(entries) {
  return entrypoints.flatMap(entrypoint => (entries[entrypoint.id]?.models || []).map(model => ({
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
  const parts = entrypoints.flatMap(entrypoint => {
    const entry = catalog.providers?.[entrypoint.id];
    if (!entry) return [];
    if (entry.models.length) return [<span key={entrypoint.id}>{entrypoint.label}: {entry.models.length.toLocaleString()} models, updated <Timestamp value={entry.fetched_at}/>{entry.error ? ' (refresh failed; retrying automatically)' : ''}</span>];
    if (entry.waiting_for_key) return [<span key={entrypoint.id}>{entrypoint.label}: waiting for an API key</span>];
    if (entry.error) return [<span key={entrypoint.id}>{entrypoint.label}: {entry.error} You can still type an entrypoint/model ID.</span>];
    return [<span key={entrypoint.id}>{entrypoint.label}: waiting for the scanner service to load its models</span>];
  });
  const text = error ? `Model lists are unavailable: ${error} You can still type an entrypoint/model ID.`
    : parts.length ? <>The scanner service refreshes these lists about once a day. {parts.map((part, index) => <React.Fragment key={index}>{index ? ' · ' : ''}{part}</React.Fragment>)}</> : 'No model lists yet. The scanner service loads them when it runs; you can still type an entrypoint/model ID.';
  return <BodyShort size="small" className="muted model-catalog-status" role="status">{text}</BodyShort>;
}

function createdOption(text) {
  const value = String(text || '').trim();
  if (!value) return false;
  const known = entrypoints.find(entrypoint => value === entrypoint.id || value.startsWith(`${entrypoint.id}/`));
  if (known && value.slice(known.id.length + 1)) {
    return {value, label: value, chipLabel: `${known.id} · ${value.slice(known.id.length + 1)}`,
      group: known.label, description: value.slice(known.id.length + 1)};
  }
  if (value.includes('/')) {
    // An OpenRouter id such as ``deepseek/deepseek-v4.1-flash-1017``.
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
export function ModelPicker({value, onChange, label, description, className = '', ...props}) {
  const {entries} = useModelCatalog();
  const values = useMemo(() => modelChain(value), [value]);
  const field = useRef(null);
  const syncing = useRef(false);
  const options = useMemo(() => buildOptions(entries), [entries]);
  const change = useRef(onChange);
  change.current = onChange;

  useEffect(() => {
    const el = field.current;
    if (!el) return;
    el.setAttribute('multiple', '');
    el.setAttribute('allow-add-new', '');
    el.setAttribute('clearable', 'false');
    el.strings = {
      loading: 'Loading models…',
      noResults: 'No matching models',
      add: query => `Use “${query}”`,
      remove: name => `Remove ${name}`,
      selectedCount: count => `${count} selected`,
    };
    el.createValue = createdOption;
    el.options = options;
    const handler = event => {
      if (syncing.current) return;
      const next = event.detail?.values;
      if (Array.isArray(next)) change.current(next);
    };
    el.addEventListener('change', handler);
    return () => el.removeEventListener('change', handler);
  }, [options]);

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
    {description && <BodyShort size="small" className="muted model-picker__description">{description}</BodyShort>}
    {values.length > 1 && <BodyShort size="small" className="model-chain-order">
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
      {saved && <Button type="button" variant="tertiary" onClick={() => {if (confirm(`Remove the saved ${entrypoint.label} key?`)) remove();}}>Remove saved key</Button>}
    </div>
  </div>;
}

function BillingForm({entrypoint, plan = {}, change}) {
  const [price, setPrice] = useState(String(plan.monthly_price_usd ?? ''));
  const [tokens, setTokens] = useState(String(plan.monthly_tokens ?? ''));
  useEffect(() => {
    setPrice(String(plan.monthly_price_usd ?? ''));
    setTokens(String(plan.monthly_tokens ?? ''));
  }, [plan.monthly_price_usd, plan.monthly_tokens]);
  const current = {price, tokens};
  const saved = {
    price: String(plan.monthly_price_usd ?? ''),
    tokens: String(plan.monthly_tokens ?? ''),
  };
  const valid = value => (value.price === '' && value.tokens === '')
    || (value.price !== '' && value.tokens !== ''
      && Number.isFinite(Number(value.price)) && Number(value.price) >= 0
      && Number.isInteger(Number(value.tokens)) && Number(value.tokens) > 0);
  const status = useAutosave(current, saved, value => change('/api/provider-billing', {
    provider: entrypoint.id,
    monthly_price_usd: value.price === '' ? null : Number(value.price),
    monthly_tokens: value.tokens === '' ? null : Number(value.tokens),
  }, null), {shouldSave: valid});
  return <div className="provider-key-field">
    <div className="autosave-heading">
      <Heading level="4" size="xsmall">Cost estimate</Heading>
      <AutosaveStatus status={status}/>
    </div>
    <div className="provider-billing-fields">
      <TextField type="number" min="0" step="0.01" inputMode="decimal"
        label="Monthly price (USD)" value={price} onChange={event => setPrice(event.target.value)}/>
      <TextField type="number" min="1" step="1" inputMode="numeric"
        label="Monthly token allowance" description="Used for subscription cost per token."
        value={tokens} onChange={event => setTokens(event.target.value)}/>
    </div>
    {!valid(current) && (price || tokens) && <BodyShort size="small">Enter both values, or clear both to remove the estimate.</BodyShort>}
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
