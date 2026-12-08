/**
 * Winnow combobox
 * ================
 *
 * A draft implementation of the component this project was started for: the
 * combobox, done properly.
 *
 * Design rules this file follows (see README for the reasoning):
 *
 *  1. Light DOM only. No Shadow DOM. A combobox is built out of IDREF
 *     relationships (`aria-controls`, `aria-activedescendant`), and IDREFs do
 *     not resolve across shadow roots. Styling hooks are class names and
 *     `data-*` attributes, the same way the browser's own controls expose state.
 *  2. The visible markup is real, inspectable HTML that a developer can read in
 *     devtools and style with plain CSS. Nothing is hidden behind a render layer.
 *  3. Behaviour follows the W3C ARIA APG combobox pattern:
 *     https://www.w3.org/WAI/ARIA/apg/patterns/combobox/
 *     DOM focus stays on the input; the "active" option is virtual focus,
 *     expressed by `aria-activedescendant`.
 *  4. Native platform features are preferred over re-implementation: the popup
 *     uses the Popover API (top layer, so it escapes overflow/transform
 *     clipping), and form participation uses `ElementInternals`.
 *
 * Status: draft, deliberately small surface area, unminified and dependency-free
 * so it can be debugged by hand in the browser console.
 */

import { fold } from './fold.js';

// Re-exported: authors and the demo fixtures import `fold` from the component.
export { fold };

export const defaultStrings = {
  loading: 'Loading…',
  noResults: 'No results',
  results: (n) => `${n} result${n === 1 ? '' : 's'} available`,
  add: (query) => `Add “${query}”`,
  added: (label, count) => `${label} added, ${count} selected`,
  removed: (label, count) => `${label} removed, ${count} selected`,
  remove: (label) => `Remove ${label}`,
  clear: 'Clear selection',
  selectedCount: (n) => `${n} selected`,
  loadError: 'Could not load options.',
  retry: 'Try again',
  showOptions: 'Show options',
  hideOptions: 'Hide options',
};

let uniqueId = 0;

import Fuse from 'fuse.js';

export class WinnowCombobox extends HTMLElement {
  static formAssociated = true;

  static observedAttributes = [
    'multiple',
    'allow-add-new',
    'allow-add-new-while-loading',
    'disabled',
    'readonly',
    'clearable',
    'required',
    'placeholder',
    'label',
    'description',
    'name',
    'value',
    'debounce',
    'min-query-length',
    'filter',
    'data-action',
    'data-query-param',
    'data-limit',
  ];

  constructor() {
    super();

    this._uid = `wn-${++uniqueId}`;
    this._internals = this.attachInternals ? this.attachInternals() : null;

    this._selected = []; // committed values: [{ value, label }]
    this._source = null; // static option source, if the author gave one
    this._results = []; // options currently rendered
    this._resultsQuery = null; // which query produced _results
    this._fetchOptions = null; // author-supplied async loader
    this._customCreateValue = null; // author-supplied "make a new option" hook
    this._strings = { ...defaultStrings };

    this._activeItems = []; // selectable entries in DOM order
    this._activeIndex = -1;
    this._query = '';
    this._queryDirty = false; // has the user edited the input since committing?
    this._loading = false;
    this._pending = false; // a debounce is running: a request is coming
    this._error = null;
    this._open = false;

    this._seq = 0; // request sequence, guards against out-of-order responses
    this._abort = null;
    this._timer = 0;
    this._wired = false;
    this._suppressFocusOpen = false; // see close({ focus: true })
    this._pendingValue = undefined; // a `value` set before connect
    this._hasPendingValue = false;
  }

  // ---------------------------------------------------------------- lifecycle

  connectedCallback() {
    if (this._wired) return;
    this._wired = true;

    // Construction happens here, not in the constructor. A custom element
    // constructor must not add children: `document.createElement` (and so
    // every framework that uses it) throws, or leaves the element permanently
    // un-upgraded, if it does. Building on connect also means author markup is
    // harvested after it exists.
    const authorInput = this.querySelector('input');
    const authorLabel = this.querySelector('label');
    const inline = this.querySelector('script[type="application/json"]');
    const inlineOptions = [...this.querySelectorAll('option, winnow-option')];
    const extras = [...this.children].filter(
      (el) =>
        el !== authorInput &&
        el !== authorLabel &&
        el !== inline &&
        !inlineOptions.includes(el),
    );

    if (inline) {
      try {
        const data = JSON.parse(inline.textContent || 'null');
        this._source = this._normalizeOptions(Array.isArray(data) ? data : (data?.options ?? []));
      } catch (error) {
        console.warn('[winnow-combobox] could not parse inline JSON options', error);
      }
    } else if (inlineOptions.length) {
      this._source = this._normalizeOptions(
        inlineOptions.map((el) => ({
          value: el.getAttribute('value') ?? el.textContent.trim(),
          label: el.getAttribute('label') ?? el.textContent.trim(),
          group: el.getAttribute('group') ?? undefined,
          keywords: el.getAttribute('keywords') ?? undefined,
          description: el.getAttribute('description') ?? undefined,
          disabled: el.hasAttribute('disabled'),
        })),
      );
    }

    this._build(authorInput, authorLabel, extras);

    this._applyAttributes();

    this.input.addEventListener('input', this._onInput);
    this.input.addEventListener('keydown', this._onInputKeydown);
    this.input.addEventListener('focus', this._onFocus);
    this.input.addEventListener('click', this._onInputClick);
    this.chips.addEventListener('click', this._onChipClick);
    this.chips.addEventListener('keydown', this._onChipKeydown);
    this.clear.addEventListener('mousedown', (event) => event.preventDefault());
    this.clear.addEventListener('click', this._onClearClick);
    this.toggle.addEventListener('mousedown', (event) => event.preventDefault());
    this.toggle.addEventListener('click', this._onToggleClick);
    // Keep DOM focus in the input when the popup is clicked, per the APG note.
    this._popover.addEventListener('mousedown', (event) => event.preventDefault());
    this._popover.addEventListener('click', this._onListClick);
    this.addEventListener('focusout', this._onFocusOut);
    window.addEventListener('resize', this._position);
    document.addEventListener('scroll', this._position, true);

    const value = this.getAttribute('value');
    if (value) this._setValue(this._valueFromAttribute(value));

    // A `value` property set before the element was connected wins over the
    // attribute, because it was set later in the author's code.
    if (this._hasPendingValue) {
      this._setValue(this._pendingValue);
      this._pendingValue = undefined;
      this._hasPendingValue = false;
    }

    this._scheduleSearch({ immediate: true });
    this._syncFormValue();
  }

  disconnectedCallback() {
    clearTimeout(this._timer);
    this._abort?.abort();
    window.removeEventListener('resize', this._position);
    document.removeEventListener('scroll', this._position, true);
    document.removeEventListener('pointerdown', this._onDocumentPointerDown, true);
  }

  attributeChangedCallback(name, oldValue, newValue) {
    if (oldValue === newValue) return;
    if (name === 'value') {
      if (this._wired) this._setValue(this._valueFromAttribute(newValue));
      return;
    }
    if (this._wired) {
      this._applyAttributes();
      if (name === 'filter' || name === 'multiple') {
        this._scheduleSearch({ immediate: true });
      } else if (
        name === 'allow-add-new' ||
        name === 'allow-add-new-while-loading' ||
        name === 'readonly' ||
        name === 'disabled'
      ) {
        this._render();
      }
    }
  }

  formResetCallback() {
    this._setValue('');
  }

  formStateRestoreCallback(state) {
    if (typeof state === 'string') this._setValue(state);
  }

  // ------------------------------------------------------------ public API

  get multiple() {
    return this.hasAttribute('multiple');
  }

  set multiple(value) {
    this.toggleAttribute('multiple', Boolean(value));
  }

  get value() {
    return this.multiple ? this._selected.map((entry) => entry.value) : (this._selected[0]?.value ?? '');
  }

  set value(value) {
    // Before the element is connected there is no field to write into yet, so
    // the value is held and applied on connect. That keeps the natural
    // `const el = document.createElement(...); el.value = ...; parent.append(el)`
    // order working.
    if (!this._wired) {
      this._pendingValue = value;
      this._hasPendingValue = true;
      return;
    }
    this._setValue(value);
  }

  get values() {
    return this._selected.map((entry) => entry.value);
  }

  get selectedOptions() {
    return this._selected.map((entry) => ({ ...entry }));
  }

  get options() {
    return [...(this._source ?? this._results)];
  }

  set options(list) {
    this._source = this._normalizeOptions(list);
    if (this._wired) this._scheduleSearch({ immediate: true });
  }

  get loading() {
    return this._loading;
  }

  /** True while a request is scheduled or in flight. */
  get pending() {
    return this._pending;
  }

  get error() {
    return this._error;
  }

  get fetchOptions() {
    return this._fetchOptions;
  }

  /** `(query, { signal, combobox }) => option[] | Promise<option[]>` */
  set fetchOptions(fn) {
    this._fetchOptions = typeof fn === 'function' ? fn : null;
    if (this._wired) this._scheduleSearch({ immediate: true });
  }

  get createValue() {
    return this._customCreateValue;
  }

  /** `(label, combobox) => option | false`. Return false to veto creation. */
  set createValue(fn) {
    this._customCreateValue = typeof fn === 'function' ? fn : null;
  }

  get strings() {
    return { ...this._strings };
  }

  set strings(value) {
    this._strings = { ...defaultStrings, ...value };
    if (this._wired) {
      this._syncAria();
      this._render();
      this._renderChips();
    }
  }

  open() {
    // A locked field has no list to offer: `readonly` must not be changeable
    // through a selection either.
    if (!this._wired) return;
    if (this._open || this.input.disabled || this.input.readOnly) return;

    this._open = true;
    this._popover.dataset.open = 'true';
    // Light dismiss, added only while the popup is open. See the handler.
    document.addEventListener('pointerdown', this._onDocumentPointerDown, true);
    try {
      this._popover.showPopover();
    } catch {
      // Already showing, or the Popover API is unavailable; the data-open
      // attribute plus CSS fallback still makes it visible.
    }

    this._position();
    this._syncAria();

    // The rendered list must correspond to the query that is current *now*.
    // After committing a value, the input holds a label that is not a search
    // query, so the previously filtered list is stale and has to be rebuilt.
    const query = this._effectiveQuery();
    if (query !== this._resultsQuery) {
      this._scheduleSearch({ immediate: true });
    } else if (!this._results.length && !this._loading && !this._pending) {
      this._scheduleSearch({ immediate: true });
    }

    // Start keyboard navigation from the committed value, but only when the
    // user has not started editing.
    if (!this.multiple && !this._queryDirty && this._selected[0]) {
      const index = this._activeItems.findIndex(
        (item) =>
          item.entry.type === 'option' &&
          String(item.entry.option.value) === String(this._selected[0].value),
      );
      if (index >= 0) this._setActive(index);
    }
  }

  close({ focus = false } = {}) {
    if (!this._open) return;

    this._open = false;
    this._popover.dataset.open = 'false';
    document.removeEventListener('pointerdown', this._onDocumentPointerDown, true);
    try {
      this._popover.hidePopover();
    } catch {
      // Ignore: not showing, or unsupported.
    }
    this._setActive(-1);
    this._syncAria();
    if (focus) {
      // Restoring focus must not immediately reopen the list: `_onFocus` opens
      // it, and the chevron can close the popup while focus is elsewhere, so
      // this would otherwise bounce straight back open. The focus event fires
      // synchronously inside `focus()`, so the flag is consumed before the call
      // returns; clearing it again is harmless when focus did not move.
      this._suppressFocusOpen = true;
      this.input.focus();
      this._suppressFocusOpen = false;
    }
  }

  // ------------------------------------------------------------- construction

  _build(authorInput, authorLabel, extras) {
    this.textContent = '';

    this.labelEl = authorLabel ?? null;
    if (!this.labelEl && this.getAttribute('label')) {
      this.labelEl = document.createElement('label');
      this.labelEl.className = 'wn-label';
      this.labelEl.textContent = this.getAttribute('label');
    }

    this.control = document.createElement('div');
    this.control.className = 'wn-control';

    // `div` rather than `ul`/`li`, with the list roles set explicitly. The
    // stylesheet lives in `@layer winnow`, so a host page's bare `ul`/`li`
    // rules (padding, margin, list markers) beat it and would indent and shift
    // the chips. A generic element removes that collision; the roles keep the
    // list semantics for assistive technology.
    this.chips = document.createElement('div');
    this.chips.className = 'wn-chips';
    this.chips.setAttribute('role', 'list');
    this.chips.hidden = true;

    this.input = authorInput ?? document.createElement('input');
    this.input.classList.add('wn-input');
    this.input.type = 'text';
    this.input.id = this.input.id || `${this._uid}-input`;
    this.input.setAttribute('role', 'combobox');
    this.input.setAttribute('aria-autocomplete', 'list');
    this.input.setAttribute('aria-haspopup', 'listbox');
    this.input.setAttribute('aria-expanded', 'false');
    this.input.setAttribute('aria-controls', `${this._uid}-listbox`);
    this.input.setAttribute('autocomplete', 'off');
    this.input.setAttribute('autocapitalize', 'off');
    this.input.spellcheck = false;
    if (this.labelEl && !this.labelEl.htmlFor) this.labelEl.htmlFor = this.input.id;

    this.toggle = document.createElement('button');
    this.toggle.type = 'button';
    this.toggle.className = 'wn-toggle';
    this.toggle.setAttribute('aria-label', defaultStrings.showOptions);
    this.toggle.innerHTML =
      '<svg viewBox="0 0 16 16" aria-hidden="true" focusable="false">' +
      '<path d="M3 6l5 5 5-5" fill="none" stroke="currentColor" stroke-width="2" ' +
      'stroke-linecap="round" stroke-linejoin="round"/></svg>';

    // The chevron promises that the list can be opened and the value changed.
    // When neither is true (`disabled` or `readonly`), a padlock replaces it:
    // decorative, not a control, and no promise it cannot keep.
    this.lock = document.createElement('span');
    this.lock.className = 'wn-lock';
    this.lock.hidden = true;
    this.lock.setAttribute('aria-hidden', 'true');
    this.lock.innerHTML =
      '<svg viewBox="0 0 16 16" aria-hidden="true" focusable="false">' +
      '<rect x="3.5" y="7" width="9" height="6.5" rx="1.2" fill="none" ' +
      'stroke="currentColor" stroke-width="1.5"/>' +
      '<path d="M5.5 7V5.2a2.5 2.5 0 0 1 5 0V7" fill="none" ' +
      'stroke="currentColor" stroke-width="1.5"/></svg>';

    this.clear = document.createElement('button');
    this.clear.type = 'button';
    this.clear.className = 'wn-clear';
    this.clear.hidden = true;
    this.clear.setAttribute('aria-label', defaultStrings.clear);
    this.clear.innerHTML =
      '<svg viewBox="0 0 12 12" aria-hidden="true" focusable="false">' +
      '<path d="M2.5 2.5l7 7M9.5 2.5l-7 7" fill="none" stroke="currentColor" ' +
      'stroke-width="1.6" stroke-linecap="round"/></svg>';

    this.control.append(this.chips, this.input, this.clear, this.toggle, this.lock);

    this._popover = document.createElement('div');
    this._popover.className = 'wn-popover';
    this._popover.setAttribute('popover', 'manual');
    this._popover.dataset.open = 'false';

    this.listbox = document.createElement('div');
    this.listbox.className = 'wn-listbox';
    this.listbox.id = `${this._uid}-listbox`;
    this.listbox.setAttribute('role', 'listbox');

    this._popover.append(this.listbox);

    // Announcements live outside the popover: a live region inside a popup that
    // may be closed is not reliably announced.
    this.live = document.createElement('div');
    this.live.className = 'wn-live';
    this.live.setAttribute('role', 'status');
    this.live.setAttribute('aria-live', 'polite');

    const nodes = [];
    if (this.labelEl) nodes.push(this.labelEl);
    nodes.push(this.control, ...extras, this._popover, this.live);
    this.append(...nodes);

    if (!('showPopover' in HTMLElement.prototype)) this.classList.add('wn-no-popover');
  }

  // ------------------------------------------------------------- attributes

  _applyAttributes() {
    const multiple = this.hasAttribute('multiple');

    if (multiple !== this._multiple) {
      this._multiple = multiple;
      this.listbox.setAttribute('aria-multiselectable', multiple ? 'true' : 'false');
      if (!multiple && this._selected.length > 1) this._selected = this._selected.slice(0, 1);
      this._renderChips();
      this._syncFormValue();
    }

    this.input.disabled = this.hasAttribute('disabled');
    this.input.readOnly = this.hasAttribute('readonly');

    // `readonly` means the user cannot change the value, not merely that the
    // text cannot be typed into: a list that could still commit a selection
    // would edit a field the author marked read-only. Both locked states drop
    // the chevron for a padlock and remove the clear affordance.
    const locked = this.input.disabled || this.input.readOnly;
    if (this.input.readOnly) this.input.setAttribute('aria-readonly', 'true');
    else this.input.removeAttribute('aria-readonly');

    this.input.placeholder = this.getAttribute('placeholder') ?? '';
    this.toggle.disabled = this.input.disabled;
    this.toggle.hidden = locked;
    this.lock.hidden = !locked;
    this.control.dataset.multiple = String(multiple);
    this.control.dataset.loading = String(this._loading || this._pending);
    this.control.dataset.disabled = String(this.input.disabled);
    this.control.dataset.readonly = String(this.input.readOnly);

    if (this.hasAttribute('required')) this.input.setAttribute('aria-required', 'true');
    else this.input.removeAttribute('aria-required');

    // The form value goes through ElementInternals on the host, so the inner
    // input must not submit a second, competing value.
    this.input.removeAttribute('name');

    if (this.labelEl && this.getAttribute('label')) {
      this.labelEl.textContent = this.getAttribute('label');
    }

    this._syncDescription();
    this._syncClearButton();
  }

  /** Optional hint between the label and the control, above the input. */
  _syncDescription() {
    const text = this.getAttribute('description');
    if (!this.descriptionEl && text) {
      this.descriptionEl = document.createElement('div');
      this.descriptionEl.className = 'wn-description';
      this.descriptionEl.id = `${this._uid}-description`;
      this.control.before(this.descriptionEl);
    }
    if (!this.descriptionEl) return;
    if (text) {
      this.descriptionEl.textContent = text;
      this.input.setAttribute('aria-describedby', this.descriptionEl.id);
    } else {
      this.descriptionEl.remove();
      this.descriptionEl = null;
      this.input.removeAttribute('aria-describedby');
    }
  }

  // ------------------------------------------------------------------ source

  _hasAsyncSource() {
    return typeof this._fetchOptions === 'function' || Boolean(this.getAttribute('data-action'));
  }

  _effectiveQuery() {
    // For a single-select, the input shows the committed label. Until the user
    // actually edits it, that label is not a search query.
    if (this.multiple) return this._query;
    return this._queryDirty ? this._query : '';
  }

  // Both of these guard against `Number(null) === 0`, which would silently turn
  // an absent attribute into a zero debounce (one request per keystroke).
  _debounceMs() {
    const raw = this.getAttribute('debounce');
    if (raw === null || raw.trim() === '') return 200;
    const value = Number(raw);
    return Number.isFinite(value) && value >= 0 ? value : 200;
  }

  _minQueryLength() {
    const raw = this.getAttribute('min-query-length');
    if (raw === null || raw.trim() === '') return 0;
    const value = Number(raw);
    return Number.isFinite(value) && value > 0 ? value : 0;
  }

  _scheduleSearch = ({ immediate = false } = {}) => {
    const query = this._effectiveQuery();

    if (!this._hasAsyncSource()) {
      this._pending = false;
      this._results = this._filterLocally(query);
      this._resultsQuery = query;
      // New options may carry the label for a value we already hold.
      this._resolvePending();
      this._render();
      return;
    }

    clearTimeout(this._timer);
    this._timer = 0;

    if (query.length < this._minQueryLength()) {
      this._pending = false;
      this._loading = false;
      this._error = null;
      this._results = [];
      this._resultsQuery = query;
      this._render();
      return;
    }

    // A request is scheduled but has not started. Until it resolves we cannot
    // know whether the typed text matches an option, so this window counts as
    // "waiting for data" for the add-new gate, so the add row cannot appear
    // for the length of the debounce.
    this._pending = true;
    this._render();

    if (immediate) this._fetch(query);
    else this._timer = setTimeout(() => this._fetch(query), this._debounceMs());
  };

  _flush() {
    if (!this._hasAsyncSource() || !this._timer) return;
    clearTimeout(this._timer);
    this._timer = 0;
    this._fetch(this._effectiveQuery());
  }

  /**
   * Local filtering of a static source.
   *
   * `includes` (the default) and `startsWith` mirror the values Open UI defines
   * for the native combobox `search` attribute, so the default behaves the way
   * the platform intends to behave.
   *
   * `words` is an extra, opt-in mode: every whitespace-separated word must
   * appear somewhere, in any order, so "cheese brown" finds "brown cheese".
   */
  _filterLocally(query) {
    const source = this._source ?? [];
    const needle = fold(query);
    if (!needle) return [...source];

    const mode = this.getAttribute('filter') ?? 'includes';

    // Fuzzy search treats each word as a term that must match, so ``glm flash``
    // finds ``GLM-5.3-Flash`` even though the punctuation breaks a substring
    // search. Fuse is already a dependency and gives typo tolerance too.
    if (mode === 'fuzzy') {
      if (!this._fuse || this._fuseSource !== source) {
        this._fuse = new Fuse(source, {
          keys: ['label', 'keywords'],
          threshold: 0.3,
          ignoreLocation: true,
          useExtendedSearch: true,
        });
        this._fuseSource = source;
      }
      return this._fuse.search(needle).map((result) => result.item);
    }

    const words = mode === 'words' ? needle.split(' ') : null;

    return source.filter((option) => {
      const haystack = [option.label, ...(option.keywords ?? [])].map(fold);
      if (words) return haystack.some((text) => words.every((word) => text.includes(word)));
      return haystack.some((text) =>
        mode === 'startsWith' ? text.startsWith(needle) : text.includes(needle),
      );
    });
  }

  async _fetch(query) {
    const token = ++this._seq;
    this._abort?.abort();
    const controller = new AbortController();
    this._abort = controller;

    this._pending = false;
    this._loading = true;
    this._error = null;
    // Keep the previous results on screen while the new ones load. The list
    // must not become empty and show only a spinner.
    this._render();
    this._announce(this._strings.loading);

    try {
      const raw = await this._callSource(query, controller.signal);
      if (token !== this._seq) return; // a newer request won

      this._loading = false;
      this._results = this._normalizeOptions(raw);
      this._resultsQuery = query;
      this._resolvePending();
      this._render();

      if (this._open) {
        this._announce(
          this._results.length
            ? this._strings.results(this._results.length)
            : this._strings.noResults,
        );
      }
    } catch (error) {
      if (controller.signal.aborted || token !== this._seq) return;

      this._loading = false;
      this._error = error;
      this._results = [];
      this._render();
      this._announce(this._strings.loadError);
      this._emit('loaderror', { error });
    }
  }

  async _callSource(query, signal) {
    if (typeof this._fetchOptions === 'function') {
      return this._fetchOptions(query, { signal, combobox: this });
    }

    const action = this.getAttribute('data-action');
    const url = new URL(action, document.baseURI);
    url.searchParams.set(this.getAttribute('data-query-param') || 'q', query);
    const limit = this.getAttribute('data-limit');
    if (limit) url.searchParams.set('limit', limit);

    const response = await fetch(url, { signal, headers: { Accept: 'application/json' } });
    if (!response.ok) throw new Error(`HTTP ${response.status} ${response.statusText}`);

    const data = await response.json();
    return Array.isArray(data) ? data : (data.options ?? data.items ?? []);
  }

  _normalizeOptions(list) {
    if (!Array.isArray(list)) return [];
    return list.map((item) => {
      const option = typeof item === 'string' ? { value: item, label: item } : { ...item };
      option.value = option.value ?? option.label;
      option.label = option.label ?? String(option.value);
      if (option.chipLabel === undefined) option.chipLabel = option.label;
      option.disabled = Boolean(option.disabled);
      if (option.keywords && !Array.isArray(option.keywords)) {
        option.keywords = String(option.keywords)
          .split(',')
          .map((part) => part.trim())
          .filter(Boolean);
      }
      if (!Array.isArray(option.keywords)) option.keywords = [];
      return option;
    });
  }

  _findOption(value) {
    for (const pool of [this._source ?? [], this._results]) {
      const hit = pool.find((option) => String(option.value) === String(value));
      if (hit) return hit;
    }
    return null;
  }

  /** Resolve any selected value whose label we did not know at set time. */
  _resolvePending() {
    let changed = false;
    for (const entry of this._selected) {
      if (!entry._unresolved) continue;
      const found = this._findOption(entry.value);
      if (found) {
        entry.label = found.label;
        entry.chipLabel = found.chipLabel || found.label;
        entry._unresolved = false;
        changed = true;
      }
    }
    if (!changed) return;

    const first = this._selected[0];
    if (!this.multiple && first) {
      this.input.value = first.label;
      this._query = first.label;
      this._queryDirty = false;
    }
    this._renderChips();
    this._syncFormValue();
  }

  // ---------------------------------------------------------------- rendering

  _render() {
    const query = this._effectiveQuery();
    const canAdd = this._canAdd();

    this.listbox.textContent = '';
    this._activeItems = [];

    let currentGroup = null;
    let groupHost = this.listbox;

    for (const option of this._results) {
      const groupName = option.group ?? '';
      if (groupName !== currentGroup) {
        currentGroup = groupName;
        groupHost = document.createElement('div');
        if (groupName) {
          groupHost.className = 'wn-group';
          groupHost.setAttribute('role', 'group');
          groupHost.setAttribute('aria-label', groupName);
          const heading = document.createElement('div');
          heading.className = 'wn-group__label';
          heading.setAttribute('aria-hidden', 'true');
          heading.textContent = groupName;
          groupHost.append(heading);
        } else {
          groupHost.className = 'wn-group wn-group--plain';
          groupHost.setAttribute('role', 'presentation');
        }
        this.listbox.append(groupHost);
      }

      groupHost.append(this._renderOption(option, query));
      this._activeItems.push({ el: groupHost.lastElementChild, entry: { type: 'option', option } });
    }

    if (canAdd) {
      const el = this._renderAddRow(query.trim());
      this.listbox.append(el);
      this._activeItems.push({ el, entry: { type: 'add', query: query.trim() } });
    }

    if (this._loading || this._pending) {
      this.listbox.append(this._renderStatus(this._strings.loading, 'loading'));
    } else if (this._error) this.listbox.append(this._renderError());
    else if (!this._results.length && !canAdd) {
      this.listbox.append(this._renderStatus(this._strings.noResults, 'empty'));
    }

    this._activeIndex = -1;
    this.input.removeAttribute('aria-activedescendant');
    this._syncAria();
    this._renderChips();
    this._activateFirstMatch();
  }

  /**
   * Automatic selection: while the user is typing, the first match becomes the
   * active option so that Enter has something to commit. Without this, a
   * keyboard user types a query and then has to press Down before Enter means
   * anything, and the user must press Down before Enter does anything.
   *
   * Deliberately not applied when the field merely opens: focusing a field must
   * not silently arm a value change.
   */
  _activateFirstMatch() {
    if (!this._open || !this._queryDirty) return;
    if (!this._effectiveQuery()) return;
    if (this._activeIndex >= 0) return;

    const index = this._firstEnabledIndex();
    if (index >= 0) this._setActive(index);
  }

  _renderOption(option, query) {
    const index = this._activeItems.length;
    const el = document.createElement('div');
    el.className = 'wn-option';
    el.id = `${this._uid}-opt-${index}`;
    el.setAttribute('role', 'option');
    el.setAttribute('aria-selected', this._isSelected(option) ? 'true' : 'false');
    if (option.disabled) el.setAttribute('aria-disabled', 'true');
    if (this._isSelected(option)) el.dataset.selected = 'true';
    el.dataset.index = String(index);
    el.append(this._highlight(option.label, query));
    if (option.description) {
      const description = document.createElement('span');
      description.className = 'wn-option__description';
      description.textContent = option.description;
      el.append(description);
    }
    return el;
  }

  _renderAddRow(query) {
    const index = this._activeItems.length;
    const el = document.createElement('div');
    el.className = 'wn-option wn-option--add';
    el.id = `${this._uid}-opt-${index}`;
    el.setAttribute('role', 'option');
    el.setAttribute('aria-selected', 'false');
    el.dataset.index = String(index);
    el.dataset.add = 'true';
    // The visible text is the accessible name: "Add “Fruitbat”" reads well.
    el.append(this._strings.add(query));
    return el;
  }

  /**
   * Loading and empty states are visual affordances, not options. They are
   * hidden from assistive technology entirely: the live region carries the same
   * message, and exposing both would announce it twice while also putting
   * non-selectable text inside a listbox.
   */
  _renderStatus(text, kind) {
    const el = document.createElement('div');
    el.className = `wn-status wn-status--${kind}`;
    el.setAttribute('role', 'presentation');
    el.setAttribute('aria-hidden', 'true');
    if (kind === 'loading') {
      const spinner = document.createElement('span');
      spinner.className = 'wn-spinner';
      spinner.setAttribute('aria-hidden', 'true');
      el.append(spinner);
    }
    el.append(text);
    return el;
  }

  _renderError() {
    const el = document.createElement('div');
    el.className = 'wn-status wn-status--error';
    el.setAttribute('role', 'presentation');
    el.append(this._strings.loadError);
    const retry = document.createElement('button');
    retry.type = 'button';
    retry.className = 'wn-retry';
    retry.dataset.retry = 'true';
    retry.textContent = this._strings.retry;
    el.append(retry);
    return el;
  }

  _highlight(label, query) {
    const fragment = document.createDocumentFragment();
    const text = String(label);
    const needle = String(query ?? '').trim();
    if (!needle) {
      fragment.append(text);
      return fragment;
    }
    // Deliberately not using `fold` here: folding can change string length
    // (æ → ae), which would misalign the highlight. Better no highlight than a
    // wrong one.
    const index = text.toLowerCase().indexOf(needle.toLowerCase());
    if (index < 0) {
      fragment.append(text);
      return fragment;
    }
    fragment.append(text.slice(0, index));
    const mark = document.createElement('mark');
    mark.className = 'wn-match';
    mark.textContent = text.slice(index, index + needle.length);
    fragment.append(mark, text.slice(index + needle.length));
    return fragment;
  }

  _renderChips() {
    if (!this.multiple) {
      this.chips.hidden = true;
      this.chips.textContent = '';
      return;
    }

    this.chips.hidden = this._selected.length === 0;
    this.chips.textContent = '';
    const locked = this.input.disabled || this.input.readOnly;
    for (const entry of this._selected) {
      const chip = document.createElement('div');
      chip.className = 'wn-chip';
      chip.setAttribute('role', 'listitem');

      const label = document.createElement('span');
      label.className = 'wn-chip__label';
      label.textContent = entry.chipLabel || entry.label;
      chip.append(label);

      // A locked field has nothing to remove: the chip is a plain token, not a
      // control, and there is no button for the keyboard to land on.
      if (!locked) {
        const remove = document.createElement('button');
        remove.type = 'button';
        remove.className = 'wn-chip__remove';
        remove.dataset.value = String(entry.value);
        remove.setAttribute('aria-label', this._strings.remove(entry.chipLabel || entry.label));
        remove.innerHTML =
          '<svg viewBox="0 0 12 12" aria-hidden="true" focusable="false">' +
          '<path d="M2.5 2.5l7 7M9.5 2.5l-7 7" fill="none" stroke="currentColor" ' +
          'stroke-width="1.6" stroke-linecap="round"/></svg>';
        chip.append(remove);
      }

      this.chips.append(chip);
    }
  }

  _isSelected(option) {
    return this._selected.some((entry) => String(entry.value) === String(option.value));
  }

  // ------------------------------------------------------------ active option

  _setActive(index) {
    const items = this._activeItems;
    if (index < 0 || index >= items.length) {
      this._activeIndex = -1;
      this.input.removeAttribute('aria-activedescendant');
      for (const item of items) item.el.removeAttribute('data-active');
      return;
    }

    this._activeIndex = index;
    for (const item of items) item.el.removeAttribute('data-active');

    const el = items[index].el;
    el.dataset.active = 'true';
    this.input.setAttribute('aria-activedescendant', el.id);
    el.scrollIntoView({ block: 'nearest' });
  }

  _moveActive(delta) {
    const items = this._activeItems;
    if (!items.length) return;

    let index = this._activeIndex;
    for (;;) {
      index += delta;
      if (index < 0 || index >= items.length) return; // clamp at the ends
      if (this._isSelectable(items[index])) break;
    }
    this._setActive(index);
  }

  // ------------------------------------------------------------------ events

  _onInput = () => {
    this._query = this.input.value;
    this._queryDirty = true;
    // Typing is an unambiguous request to search, so it reopens a list that was
    // dismissed with Escape. Text input and the popup should never disagree
    // about whether a search is in progress.
    if (!this._open) this.open();
    this._scheduleSearch();
  };

  _onFocus = () => {
    // Focus restored by `close({ focus: true })` must not reopen the list.
    if (this._suppressFocusOpen) return;
    this.open();
  };

  /**
   * Clicking an already-focused field must reopen the popup. After committing a
   * value the field keeps focus, so `focus` never fires again and a mouse user
   * would otherwise have no way back into the list.
   */
  _onInputClick = () => {
    if (!this._open) this.open();
  };

  _onToggleClick = () => {
    if (this._open) this.close({ focus: true });
    else this.open();
  };

  _onListClick = (event) => {
    if (event.target.closest('[data-retry]')) {
      this._fetch(this._effectiveQuery());
      return;
    }
    const el = event.target.closest('.wn-option');
    if (!el) return;
    const item = this._activeItems[Number(el.dataset.index)];
    if (!item || item.entry.option?.disabled) return;
    this._select(item.entry);
  };

  _onFocusOut = (event) => {
    if (this.contains(event.relatedTarget)) return;
    this.close();
    this._reconcile();
  };

  /**
   * Light dismiss: an outside press closes the popup.
   *
   * The popup is a `popover="manual"`, which the platform does not dismiss on
   * an outside press, and focus alone is not enough. The chevron opens the list
   * without moving focus into the field, so no `focusout` follows, and a press
   * on an element that suppresses `mousedown` never moves focus either. A
   * capture-phase `pointerdown` closes it before the press lands anywhere else,
   * which is what a native popup does. Focus is left alone: if it moves, the
   * `focusout` handler still reconciles the edit.
   *
   * The popover is a child of this element, so `contains` covers the input, the
   * chips, the toggle and the list itself.
   */
  _onDocumentPointerDown = (event) => {
    if (this.contains(event.target)) return;
    this.close();
  };

  _onInputKeydown = (event) => {
    const isOpen = this._open;

    switch (event.key) {
      case 'ArrowDown':
        if (event.altKey) {
          event.preventDefault();
          this.open();
          return;
        }
        event.preventDefault();
        this._flush();
        if (!isOpen) {
          this.open();
          this._setActive(this._firstEnabledIndex());
        } else {
          this._moveActive(1);
        }
        return;

      case 'ArrowUp':
        if (event.altKey) {
          event.preventDefault();
          this.close({ focus: true });
          return;
        }
        if (!isOpen) {
          event.preventDefault();
          this.open();
          this._setActive(this._lastEnabledIndex());
        } else {
          event.preventDefault();
          this._moveActive(-1);
        }
        return;

      case 'Enter': {
        if (!isOpen) return; // let the form submit
        const item = this._activeItems[this._activeIndex];
        if (!item) return;

        // While waiting for data there is nothing trustworthy to commit, with
        // one deliberate exception: if the author opted into
        // `allow-add-new-while-loading`, the "add" row is exactly what the user
        // aimed at and may be committed. Existing options may not, because the
        // ones on screen belong to a previous, stale query.
        const waiting = this._loading || this._pending;
        if (waiting) {
          if (item.entry.type !== 'add') return;
          if (!this.hasAttribute('allow-add-new-while-loading')) return;
        }
        if (this._error) return;

        event.preventDefault();
        this._select(item.entry);
        return;
      }

      case 'Escape':
        if (isOpen) {
          // Cancel the edit in progress: close, and discard what was typed
          // without touching the committed value.
          event.preventDefault();
          this.close();
          this._restoreCommitted();
        } else if (this._clearable() && !this.multiple) {
          // With the list already closed, Escape clears the field. This is the
          // behaviour the APG lists as optional, and it is what the platform's
          // own search field does, so it is the least surprising choice.
          event.preventDefault();
          this._clear({ focus: true });
        }
        return;

      case 'Home':
        if (isOpen) {
          event.preventDefault();
          this._setActive(this._firstEnabledIndex());
        }
        return;

      case 'End':
        if (isOpen) {
          event.preventDefault();
          this._setActive(this._lastEnabledIndex());
        }
        return;

      case 'Tab':
        if (isOpen) this.close({ focus: false });
        return;

      case 'Backspace':
        if (this.multiple && this.input.value === '' && this._selected.length) {
          event.preventDefault();
          this._removeByValue(this._selected[this._selected.length - 1].value);
        }
        return;

      case 'ArrowLeft':
        if (this.multiple && this.input.value === '' && this._selected.length) {
          event.preventDefault();
          this._focusChip(this._selected.length - 1);
        }
        return;

      case 'ArrowRight':
        if (this.multiple && this.input.value === '' && this._selected.length) {
          event.preventDefault();
          this._focusChip(0);
        }
        return;

      default:
        return;
    }
  };

  _onChipClick = (event) => {
    const button = event.target.closest('.wn-chip__remove');
    if (!button) return;
    this._removeByValue(button.dataset.value);
  };

  _onChipKeydown = (event) => {
    const button = event.target.closest('.wn-chip__remove');
    if (!button) return;

    const buttons = [...this.chips.querySelectorAll('.wn-chip__remove')];
    const index = buttons.indexOf(button);

    switch (event.key) {
      case 'Backspace':
      case 'Delete':
        event.preventDefault();
        this._removeByValue(button.dataset.value);
        this._focusChip(index);
        return;
      case 'ArrowLeft':
        event.preventDefault();
        if (index > 0) buttons[index - 1].focus();
        else this.input.focus();
        return;
      case 'ArrowRight':
        event.preventDefault();
        if (index < buttons.length - 1) buttons[index + 1].focus();
        else this.input.focus();
        return;
      case 'ArrowUp':
        event.preventDefault();
        this.input.focus();
        this.open();
        return;
      case 'Escape':
        event.preventDefault();
        this.input.focus();
        return;
      default:
        return;
    }
  };

  /**
   * Whether an entry may become the active option right now.
   *
   * While a request is scheduled or in flight, the options on screen belong to
   * the previous query. Arming them would let the user highlight something they
   * are not allowed to commit, so during that window the only selectable entry
   * is the "add new value" row (which only exists when the author opted into
   * `allow-add-new-while-loading`).
   */
  _isSelectable(item) {
    if (item.entry.option?.disabled === true) return false;
    if (this._loading || this._pending) return item.entry.type === 'add';
    return true;
  }

  _firstEnabledIndex() {
    return this._activeItems.findIndex((item) => this._isSelectable(item));
  }

  _lastEnabledIndex() {
    for (let index = this._activeItems.length - 1; index >= 0; index -= 1) {
      if (this._isSelectable(this._activeItems[index])) return index;
    }
    return -1;
  }

  _focusChip(index) {
    const buttons = [...this.chips.querySelectorAll('.wn-chip__remove')];
    if (!buttons.length) {
      this.input.focus();
      return;
    }
    const clamped = Math.max(0, Math.min(index, buttons.length - 1));
    buttons[clamped].focus();
  }

  // ---------------------------------------------------------------- selection

  _select(entry) {
    // Defence in depth: the popup cannot be opened while locked, but a stray
    // call must not edit a read-only or disabled value.
    if (this.input.disabled || this.input.readOnly) return;

    if (entry.type === 'add') {
      const created = this._createOption(entry.query);
      if (created) this._adoptCreated(created);
      return;
    }
    this._commit(entry.option);
  }

  /** Insert a newly created option into the list and commit it. */
  _adoptCreated(created) {
    if (this._source) this._source.push(created);
    this._results = this._results.concat(created);
    this._emit('add', created);
    this._commit(created, { created: true });
  }

  _createOption(label) {
    const text = String(label ?? '').trim();
    if (!text) return null;
    if (typeof this._customCreateValue === 'function') {
      const made = this._customCreateValue(text, this);
      if (made === false || made === null || made === undefined) return null;
      return this._normalizeOptions([made])[0];
    }
    return { value: text, label: text, keywords: [], disabled: false, created: true };
  }

  _commit(option, { created = false } = {}) {
    if (this.multiple) {
      const index = this._selected.findIndex(
        (entry) => String(entry.value) === String(option.value),
      );
      let added;
      if (index >= 0) {
        this._selected.splice(index, 1);
        added = false;
      } else {
        this._selected.push({ value: option.value, label: option.label, chipLabel: option.chipLabel });
        added = true;
      }

      this.input.value = '';
      this._query = '';
      this._queryDirty = true;

      this._renderChips();
      this._syncFormValue();
      // The query was just cleared, so the list now represents a different
      // query than the one that produced it.
      this._scheduleSearch();
      this.input.focus();
      this._emit('change', { values: this.values, option, added, created });
      this._announce(
        added
          ? this._strings.added(option.label, this._selected.length)
          : this._strings.removed(option.label, this._selected.length),
      );
      return;
    }

    this._selected = [{ value: option.value, label: option.label, chipLabel: option.chipLabel }];
    this.input.value = option.label;
    this._query = option.label;
    this._queryDirty = false;

    this._renderChips();
    this._syncFormValue();
    this._render();
    this.close();
    this._emit('change', { value: option.value, option, created });
  }

  _removeByValue(value) {
    // A locked field keeps its values: no pointer removal, no Backspace.
    if (this.input.disabled || this.input.readOnly) return;

    const index = this._selected.findIndex((entry) => String(entry.value) === String(value));
    if (index < 0) return;

    const [removed] = this._selected.splice(index, 1);
    this._renderChips();
    this._syncFormValue();
    this._render();
    this._emit('change', { values: this.values, option: removed, added: false });
    this._announce(this._strings.removed(removed.label, this._selected.length));
  }

  /** The `value` attribute is a comma-separated list in multi-select mode. */
  _valueFromAttribute(raw) {
    if (raw === null) return [];
    if (!this.multiple) return raw;
    return raw
      .split(',')
      .map((part) => part.trim())
      .filter(Boolean);
  }

  _setValue(value) {
    const values = Array.isArray(value)
      ? value
      : value === null || value === undefined || value === ''
        ? []
        : [value];

    this._selected = values.map((entry) => {
      const found = this._findOption(entry);
      if (found) return { value: found.value, label: found.label, chipLabel: found.chipLabel };
      return { value: entry, label: String(entry), chipLabel: String(entry), _unresolved: true };
    });

    if (!this.multiple) this._selected = this._selected.slice(0, 1);

    const first = this._selected[0];
    if (!this.multiple) {
      this.input.value = first ? first.label : '';
      this._query = this.input.value;
      this._queryDirty = false;
    }

    this._renderChips();
    this._syncFormValue();
    this._render();
    this._emit('change', { values: this.values, option: null, added: false });
  }

  /**
   * On blur, the component commits only text that names a value without
   * ambiguity. The rule is deliberately narrow.
   *
   *   - empty            -> clear the value. Empty is a legitimate state for
   *                         something that looks like a text field; `required`
   *                         is what makes it an error. With `clearable="false"`
   *                         the committed value is restored instead.
   *   - exact option     -> commit it. The typed text names one value.
   *   - creation allowed -> commit the typed text as a new value, subject to
   *                         the same "we do not know yet" window as the Add row.
   *   - anything else    -> revert to the committed value. A partial match is
   *                         an abandoned search, not a choice, and keeping
   *                         invalid text would leave the field looking filled
   *                         while submitting nothing.
   */
  _reconcile() {
    if (this.multiple) {
      this._restoreCommitted();
      return;
    }

    const text = this.input.value.trim();

    if (!text) {
      // `clearable="false"` means the field always holds a value once it has
      // one, including when the text is deleted by hand. The property setter and
      // a form reset are still allowed to empty it: this constrains the user's
      // affordances, not the author's API.
      if (!this._clearable()) {
        this._restoreCommitted();
        return;
      }
      if (this._selected.length) this._clear();
      else if (this.input.value) {
        this.input.value = '';
        this._query = '';
        this._queryDirty = false;
        this._render();
      }
      return;
    }

    const match = this._findByLabel(text);
    if (match) {
      const current = this._selected[0];
      if (current && String(current.value) === String(match.value)) {
        // Already committed: only normalise the displayed label.
        this.input.value = match.label;
        this._query = match.label;
        this._queryDirty = false;
        this._render();
      } else {
        this._commit(match);
      }
      return;
    }

    if (this._canAdd()) {
      const created = this._createOption(text);
      if (created) {
        this._adoptCreated(created);
        return;
      }
    }

    this._restoreCommitted();
  }

  /** The option whose label is exactly this text, ignoring case and spacing. */
  _findByLabel(text) {
    const needle = fold(text);
    for (const pool of [this._results, this._source ?? []]) {
      const hit = pool.find((option) => !option.disabled && fold(option.label) === needle);
      if (hit) return hit;
    }
    return null;
  }

  _clearable() {
    return this.getAttribute('clearable') !== 'false';
  }

  /** Empty the field: no value, no text. */
  _clear({ focus = false } = {}) {
    const hadValue = this._selected.length > 0;
    const hadText = this.input.value !== '';
    if (!hadValue && !hadText) return;

    this._selected = [];
    this.input.value = '';
    this._query = '';
    this._queryDirty = false;

    this._renderChips();
    this._syncFormValue();
    this._scheduleSearch();

    if (hadValue) {
      this._emit('change', {
        value: this.multiple ? [] : '',
        values: [],
        option: null,
        added: false,
        cleared: true,
      });
    }
    if (focus) this.input.focus();
  }

  _onClearClick = () => {
    this._clear({ focus: true });
  };

  /** Put the field back to the committed value, discarding an edit. */
  _restoreCommitted() {
    if (this.multiple) {
      if (!this.input.value) return;
      this.input.value = '';
      this._query = '';
      this._queryDirty = true;
      this._scheduleSearch();
      return;
    }

    const committed = this._selected[0];
    const target = committed ? committed.label : '';
    if (this.input.value === target && !this._queryDirty) return;

    this.input.value = target;
    this._query = target;
    this._queryDirty = false;
    this._render();
  }

  _canAdd() {
    if (!this.hasAttribute('allow-add-new')) return false;
    const query = this._effectiveQuery().trim();
    if (!query) return false;
    if (this._error) return false;
    if (this.input.disabled || this.input.readOnly) return false;

    // While a request is in flight, or is scheduled and has not resolved yet,
    // we do not know whether the typed text is an existing option. We must not
    // offer to create it. Opting into that risk is explicit.
    const waiting = this._loading || this._pending;
    if (waiting && !this.hasAttribute('allow-add-new-while-loading')) return false;
    if (this._exactMatch(query)) return false;

    return true;
  }

  _exactMatch(query) {
    const needle = fold(query);
    const pools = [this._results, this._source ?? []];
    return pools.some((pool) => pool.some((option) => fold(option.label) === needle));
  }

  // ------------------------------------------------------------------- forms

  _syncFormValue() {
    if (!this._internals) return;

    const name = this.getAttribute('name');
    if (!name) {
      this._internals.setFormValue(null);
    } else {
      const data = new FormData();
      for (const entry of this._selected) data.append(name, entry.value);
      if (!this._selected.length && !this.multiple) data.append(name, '');
      this._internals.setFormValue(data);
    }

    if (this.hasAttribute('required') && !this._selected.length) {
      this._internals.setValidity(
        { valueMissing: true },
        this.getAttribute('required-message') || 'Please select a value.',
        this.input,
      );
    } else {
      this._internals.setValidity({});
    }
  }

  // ----------------------------------------------------------------- chrome

  _syncClearButton() {
    if (!this.clear) return;
    this.clear.setAttribute('aria-label', this._strings.clear);
    this.clear.hidden = !(
      this._clearable() &&
      !this.multiple &&
      this._selected.length > 0 &&
      !this.input.disabled &&
      !this.input.readOnly
    );
    this.clear.disabled = this.input.disabled;
  }

  _syncAria() {
    this._syncClearButton();
    this.input.setAttribute('aria-expanded', this._open ? 'true' : 'false');
    this.toggle.setAttribute('aria-label', this._open ? this._strings.hideOptions : this._strings.showOptions);
    this.toggle.setAttribute('aria-expanded', this._open ? 'true' : 'false');
    this.control.dataset.open = String(this._open);
    this.control.dataset.loading = String(this._loading || this._pending);
  }

  _announce(message) {
    if (!message) return;
    this.live.textContent = '';
    // Re-setting the text in a later frame makes repeat announcements work.
    requestAnimationFrame(() => {
      this.live.textContent = message;
    });
  }

  _emit(type, detail) {
    this.dispatchEvent(new CustomEvent(type, { bubbles: true, composed: true, detail }));
  }

  _position = () => {
    if (!this._open) return;
    // In the no-popover fallback the popup is positioned by CSS relative to the
    // host, so viewport-based inline coordinates would be wrong.
    if (this.classList.contains('wn-no-popover')) return;

    const rect = this.control.getBoundingClientRect();
    const gap = 4;
    const preferred = 320;
    const spaceBelow = window.innerHeight - rect.bottom - gap;
    const spaceAbove = rect.top - gap;
    const flip = spaceBelow < Math.min(preferred, 160) && spaceAbove > spaceBelow;
    const available = Math.max(120, Math.min(preferred, flip ? spaceAbove : spaceBelow));

    this._popover.style.left = `${Math.round(rect.left)}px`;
    this._popover.style.width = `${Math.round(rect.width)}px`;
    this._popover.style.maxHeight = `${Math.round(available)}px`;

    if (flip) {
      this._popover.style.top = 'auto';
      this._popover.style.bottom = `${Math.round(window.innerHeight - rect.top + gap)}px`;
    } else {
      this._popover.style.bottom = 'auto';
      this._popover.style.top = `${Math.round(rect.bottom + gap)}px`;
    }
  };
}

if (!customElements.get('winnow-combobox')) {
  customElements.define('winnow-combobox', WinnowCombobox);
}
