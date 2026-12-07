import { useUrlSearchParams } from 'use-url-search-params';

const text = value => (typeof value === 'string' && value ? value : null);
const page = value => {
  const number = Number(value);
  return Number.isInteger(number) && number > 1 ? number : null;
};
/** Decode the DataGrid sort order stored as `column:direction,...`. */
export function sortFromParam(value) {
  if (typeof value !== 'string' || !value) return null;
  const parts = value.split(',').map(part => {
    const [columnId, direction] = part.split(':');
    return columnId && (direction === 'asc' || direction === 'desc') ? {columnId, direction} : null;
  }).filter(Boolean);
  return parts.length ? parts : null;
}

/** Encode a DataGrid sort order as one stable URL value. */
export function sortParam(order) {
  return order?.length ? order.map(({columnId, direction}) => `${columnId}:${direction}`).join(',') : null;
}

/**
 * Shared URL state for list pages. Filters, search, page and sort are the
 * single source of truth, so a reload or a shared link shows the same view.
 * Values stay in their URL form; callers decode the ones they need.
 */
export function useListQuery() {
  return useUrlSearchParams(
    {q: null, filter: null, page: null, sort: null},
    {q: text, filter: text, page, sort: text},
    true,
  );
}
