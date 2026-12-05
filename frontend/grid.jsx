import React from "react";
import { Search } from "@navikt/ds-react";
import { DataGrid } from "@navikt/ds-react/PREVIEW/DataGrid";

export const gridDefaults = columns => ({
  rowDensity: "standard",
  textSize: "small",
  zebraStripes: false,
  columnDividers: true,
  truncateContent: false,
  columnDisplay: columns.map(column => ({ id: column.id, visible: column.isRowHeader || column.id === "actions" ? "always" : true })),
});

// Size one column from the scroll container and the other columns' defaults.
// Aksel switches a resized column to a fixed width and handles any overflow.
export function fitGridColumn(columns, id, reservedWidth = 0) {
  const otherWidths = columns.reduce((sum, column) => sum + (column.id === id ? 0 : column.width.defaultValue), 0);
  return columns.map(column => column.id === id ? {
    ...column,
    width: {
      ...column.width,
      defaultValue: `max(${column.width.defaultValue / 16}rem, calc(100cqi - ${otherWidths / 16}rem - ${reservedWidth + 1}px))`,
    },
  } : column);
}

// DataGrid exposes sort controls but intentionally leaves sorting to the app.
export function compareGridRows(a, b, sortOrder, values, key) {
  const av = values(a), bv = values(b);
  for (const { columnId, direction } of sortOrder) {
    const x = av[columnId], y = bv[columnId];
    const xMissing = x == null || x === "", yMissing = y == null || y === "";
    if (xMissing !== yMissing) return xMissing ? 1 : -1;
    if (xMissing) continue;
    const comparison = typeof x === "number" && typeof y === "number" ? x - y : String(x).localeCompare(String(y), undefined, { numeric: true });
    if (comparison) return direction === "asc" ? comparison : -comparison;
  }
  return key(a).localeCompare(key(b));
}

export function FilterableGrid({ label, query, onQueryChange, filters, tableProps, ...gridProps }) {
  const filterLabel = `Filter ${label.toLowerCase()}`;
  return <DataGrid {...gridProps}>
    <div className="toolbar">
      <Search className="search" size="small" variant="simple" label={filterLabel} hideLabel
        placeholder={filterLabel} clearButtonLabel="Clear filter" value={query} onChange={onQueryChange} />
      {filters && <div className="toolbar-filters">{filters}</div>}
      <div className="table-preferences">
        <DataGrid.Preferences aria-label={`Customize ${label.toLowerCase()} table`} fields={{columnDividers: false}}>Table settings</DataGrid.Preferences>
      </div>
    </div>
    <DataGrid.Table aria-label={label} {...tableProps} />
  </DataGrid>;
}
