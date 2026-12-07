/**
 * Text folding.
 *
 * One implementation, shared by the component (matching and "is this an
 * existing option?") and by the demo API in `serve.mjs` (filtering what it
 * sends back). Duplicating it would let the endpoint disagree with the field
 * about whether "tromso" matches "Tromsø", which is exactly the kind of bug
 * this function exists to prevent.
 *
 * The module is deliberately free of DOM access so it can run in Node.
 */

/** Letters that NFD normalization does not fold. Norwegian matters here. */
const LETTER_FOLD = [
  [/æ/g, 'ae'],
  [/ø/g, 'o'],
  [/å/g, 'a'],
  [/ä/g, 'a'],
  [/ö/g, 'o'],
  [/ü/g, 'u'],
  [/ß/g, 'ss'],
  [/œ/g, 'oe'],
];

/**
 * Normalize a string for comparison: lowercase, fold special letters, strip
 * combining marks, collapse whitespace. Used for filtering and for deciding
 * whether typed text is an existing option or a new value.
 */
export function fold(value) {
  let out = String(value ?? '').toLowerCase();
  for (const [pattern, replacement] of LETTER_FOLD) out = out.replace(pattern, replacement);
  return out
    .normalize('NFD')
    .replace(/\p{M}/gu, '')
    .replace(/\s+/g, ' ')
    .trim();
}
