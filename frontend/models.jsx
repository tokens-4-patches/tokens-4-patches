import React, { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from 'react';
import { BodyShort, Select, UNSAFE_Combobox } from '@navikt/ds-react';
import Fuse from 'fuse.js';
import { Timestamp } from './shared';

// Mirrors scripts/providers.py.
export const providers = [
  {id: 'openrouter', label: 'OpenRouter', env: 'OPENROUTER_API_KEY', placeholder: 'author/model'},
  {id: 'zai-coding-plan', label: 'Z.AI Coding Plan', env: 'ZAI_API_KEY', placeholder: 'glm-5.4'},
];
const DEFAULT_PROVIDER = providers[0].id;
const EMPTY_QUERY_RESULTS = 12;
const QUERY_RESULTS = 50;
const POLL_MS = 5000;
// Give up polling a list that stays empty without the cache changing.
const MAX_QUIET_POLLS = 60;
const VARIANT = /:|^~/;
const EMPTY = {models: [], ids: [], index: null};
const ENV_FILE = '${XDG_CONFIG_HOME:-$HOME/.config}/tokens-4-patches/.env';

const CatalogContext = createContext({entries: {}, catalog: {providers: {}}, error: '', check: async () => {}});

/** Split ``provider/model``.  Anything else is a bare OpenRouter slug. */
export function splitModel(value) {
  const model = String(value || '');
  const provider = providers.find(item => model.startsWith(`${item.id}/`));
  return provider ? {provider: provider.id, model: model.slice(provider.id.length + 1)} : {provider: DEFAULT_PROVIDER, model};
}

export const joinModel = (provider, model) => model ? `${provider}/${model}` : '';

function indexModels(list) {
  if (!list?.length) return EMPTY;
  // ``search`` drops separators, so "gpt5" matches "openai/gpt-5.1".
  const models = list.map(model => ({...model, search: model.id.toLowerCase().replace(/[^a-z0-9]/g, '')}));
  return {models, ids: models.map(model => model.id),
    index: new Fuse(models, {keys: ['id', 'name', 'search'], threshold: 0.3, ignoreLocation: true, includeScore: true})};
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
  const entries = useMemo(() => Object.fromEntries(Object.entries(catalog.providers || {}).map(([id, entry]) => [id, indexModels(entry.models)])), [catalog]);
  const value = useMemo(() => ({entries, catalog, error, check: () => load()}), [entries, catalog, error, load]);
  return <CatalogContext.Provider value={value}>{children}</CatalogContext.Provider>;
}

export const useModelCatalog = () => useContext(CatalogContext);

// Every search term must match, in any order, in the id or the name.  Fuse
// ranks typo-tolerant matches; variants (:free, :batch, ~alias) sort just
// below the model they belong to, and shorter ids win ties.
export function searchModels(entry, query) {
  const terms = query.trim().split(/\s+/).filter(Boolean);
  if (!entry.index) return [];  // this provider's list has not loaded yet
  if (!terms.length) return entry.ids.slice(0, EMPTY_QUERY_RESULTS);
  let matches;
  for (const term of terms) {
    const found = new Map(entry.index.search(term).map(result => [result.item.id, result.score + (VARIANT.test(result.item.id) ? 0.05 : 0)]));
    if (!matches) matches = found;
    else for (const [id, score] of matches) {
      if (!found.has(id)) matches.delete(id);
      else matches.set(id, score + found.get(id));
    }
  }
  return [...matches].sort((a, b) => a[1] - b[1] || a[0].length - b[0].length || a[0].localeCompare(b[0])).slice(0, QUERY_RESULTS).map(([id]) => id);
}

const relative = new Intl.RelativeTimeFormat(undefined, {numeric: 'auto'});
function updated(fetchedAt) {
  const hours = Math.round((Date.now() - Date.parse(fetchedAt)) / 3600e3);
  return hours < 48 ? relative.format(-hours, 'hour') : relative.format(-Math.round(hours / 24), 'day');
}

/** Which providers have a key.  The scanner records this in the cache; no key reaches the browser. */
export function ModelProviderStatus() {
  const {catalog} = useModelCatalog();
  return <ul className="model-provider-list">{providers.map(provider => {
    const saved = catalog.providers?.[provider.id]?.key_configured;
    const text = saved === true ? 'Key present in the scanner environment.'
      : saved === false ? `No key. Add ${provider.env}=... to ${ENV_FILE}, then restart the scanner service.`
      : 'Not checked yet. The scanner service checks when it runs.';
    return <li key={provider.id}><BodyShort size="small"><strong>{provider.label}</strong> ({provider.env}): {text}</BodyShort></li>;
  })}</ul>;
}

export function ModelCatalogStatus() {
  const {catalog, error} = useModelCatalog();
  const parts = providers.flatMap(provider => {
    const entry = catalog.providers?.[provider.id];
    if (!entry) return [];
    if (entry.models.length) return [<span key={provider.id}>{provider.label}: {entry.models.length.toLocaleString()} models, updated <Timestamp value={entry.fetched_at}>{updated(entry.fetched_at)}</Timestamp>{entry.error ? ' (refresh failed; retrying automatically)' : ''}</span>];
    if (entry.waiting_for_key) return [<span key={provider.id}>{provider.label}: no key, so its models are not listed</span>];
    if (entry.error) return [<span key={provider.id}>{provider.label}: {entry.error} You can still type a model ID.</span>];
    return [<span key={provider.id}>{provider.label}: waiting for the scanner service to load its models</span>];
  });
  const text = error ? `Model lists are unavailable: ${error} You can still type a model ID.`
    : parts.length ? <>The scanner service refreshes these lists about once a day. {parts.map((part, index) => <React.Fragment key={index}>{index ? ' · ' : ''}{part}</React.Fragment>)}</> : 'No model lists yet. The scanner service loads them when it runs; you can still type a model ID.';
  return <BodyShort size="small" className="muted model-catalog-status" role="status">{text}</BodyShort>;
}

export function ModelPicker({value, onChange, label, className = '', size, ...props}) {
  const {entries} = useModelCatalog();
  const current = splitModel(value);
  // The selector follows the value, but keeps the user's choice while blank.
  const [provider, setProvider] = useState(current.provider);
  useEffect(() => {if (current.model) setProvider(current.provider);}, [current.model, current.provider]);
  const entry = entries[provider] || EMPTY;
  const options = useMemo(() => searchModels(entry, current.model), [entry, current.model]);
  const update = text => onChange(joinModel(provider, text));
  // Aksel clears its search input after selecting an option.  Keep the typed
  // model ID; Escape still clears it.
  const selecting = useRef(false);
  return <div className={`model-picker ${className}`}>
    <Select className="model-picker__provider" label="Provider" hideLabel aria-label={label.replace(/\bmodel\b/i, 'provider')} size={size} value={provider}
      onChange={e => {setProvider(e.target.value); onChange('');}}>
      {providers.map(item => <option key={item.id} value={item.id}>{item.label}</option>)}
    </Select>
    <UNSAFE_Combobox {...props} className="model-picker__model" label={label} size={size}
      placeholder={providers.find(item => item.id === provider)?.placeholder}
      options={entry.ids} filteredOptions={options} selectedOptions={[]} shouldShowSelectedOptions={false}
      value={current.model}
      onClear={e => {if (e.type === 'blur') selecting.current = true;}}
      onChange={text => {if (selecting.current && text === '') {selecting.current = false; return;} selecting.current = false; update(text);}}
      onToggleSelected={(id, selected) => {if (selected) {selecting.current = true; update(id);}}}/>
  </div>;
}
