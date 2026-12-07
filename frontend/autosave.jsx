import React, { useEffect, useRef, useState } from 'react';
import { useDebouncedCallback } from 'use-debounce';

const statusText = {
  pending: 'Unsaved changes',
  saving: 'Saving…',
  saved: 'Saved',
  error: 'Not saved',
};

/**
 * Debounced write for settings that no longer have a Save button.
 *
 * `current` and `saved` must already be normalized to the same shape. The hook
 * owns the debounce and the small status line so every autosaved control
 * behaves the same way. `save` resolves to true only when the write succeeded.
 */
export function useAutosave(current, saved, save, { delay = 700, shouldSave, onSaved } = {}) {
  const currentKey = JSON.stringify(current);
  const savedKey = JSON.stringify(saved);
  const [status, setStatus] = useState('idle');
  const currentRef = useRef(current);
  const savedRef = useRef(saved);
  const saveRef = useRef(save);
  const shouldSaveRef = useRef(shouldSave);
  const onSavedRef = useRef(onSaved);
  currentRef.current = current;
  savedRef.current = saved;
  saveRef.current = save;
  shouldSaveRef.current = shouldSave;
  onSavedRef.current = onSaved;

  const debounced = useDebouncedCallback(async () => {
    const value = currentRef.current;
    if (JSON.stringify(value) === JSON.stringify(savedRef.current)) return;
    if (shouldSaveRef.current && !shouldSaveRef.current(value)) return;
    setStatus('saving');
    const ok = await saveRef.current(value);
    setStatus(ok ? 'saved' : 'error');
    if (ok && onSavedRef.current) onSavedRef.current(value);
  }, delay);

  useEffect(() => {
    if (currentKey === savedKey) {
      debounced.cancel();
      setStatus(previous => previous === 'error' ? 'idle' : previous);
      return;
    }
    if (shouldSaveRef.current && !shouldSaveRef.current(current)) {
      debounced.cancel();
      return;
    }
    setStatus('pending');
    debounced();
  }, [currentKey, savedKey, debounced]);

  useEffect(() => () => debounced.cancel(), [debounced]);

  return status;
}

export function AutosaveStatus({ status, className = '' }) {
  const text = statusText[status];
  if (!text) return null;
  return <span className={`autosave-status is-${status} ${className}`.trim()} role="status">{text}</span>;
}
