import React, { useState } from "react";
import { Search } from "@navikt/ds-react";
import { DataGrid } from "@navikt/ds-react/PREVIEW/DataGrid";

// The only module that talks to Aksel's DataGrid. Pages describe columns and
// rows; this molecule owns the toolbar, sizing, resizing and overall layout.
const DEFAULT_COLUMN_WIDTH = 140;
const ACTION_CELL_WIDTH = 56; // keep in sync with the action-cell width in theme.css

export const gridDefaults = columns => ({
  rowDensity: "standard",
  textSize: "small",
  zebraStripes: false,
  columnDividers: true,
  truncateContent: false,
  columnDisplay: columns.map(column => ({ id: column.id, visible: column.isRowHeader || column.id === "actions" ? "always" : true })),
});

const SETTINGS_PREFIX = "t4p-grid-settings";

function mergeGridSettings(saved, fallback) {
  if (!saved || !fallback) return saved || null;
  const savedDisplay = Array.isArray(saved.columnDisplay) ? saved.columnDisplay : null;
  if (!savedDisplay || !Array.isArray(fallback.columnDisplay)) return {...fallback, ...saved};
  const fallbackById = new Map(fallback.columnDisplay.map(item => [item.id, item]));
  const seen = new Set();
  const columnDisplay = [];
  for (const item of savedDisplay) {
    const column = fallbackById.get(item.id);
    if (!column || seen.has(item.id)) continue;
    seen.add(item.id);
    columnDisplay.push({...column, visible: item.visible});
  }
  // A column added in a later version still appears after the saved ones.
  for (const item of fallback.columnDisplay) if (!seen.has(item.id)) columnDisplay.push(item);
  return {...fallback, ...saved, columnDisplay};
}

function readGridSettings(label, fallback) {
  try {
    const saved = JSON.parse(localStorage.getItem(`${SETTINGS_PREFIX}:${label}`) || "null");
    return saved && typeof saved === "object" && !Array.isArray(saved) ? mergeGridSettings(saved, fallback) : null;
  } catch { return null; }
}

function writeGridSettings(label, settings) {
  try { localStorage.setItem(`${SETTINGS_PREFIX}:${label}`, JSON.stringify(settings)); } catch {}
}

function columnWidth(column) {
  const width = column.width?.defaultValue;
  return typeof width === "number" && Number.isFinite(width) && width > 0 ? width : DEFAULT_COLUMN_WIDTH;
}

// A column can claim a share of the space left over from fixed columns with
// width.grow. Weights are relative: grow: 3 takes three times the leftover
// space of grow: 1. The default width acts as the column's minimum.
function growWeight(column) {
  const grow = column.width?.grow;
  return typeof grow === "number" && Number.isFinite(grow) && grow > 0 ? grow : 0;
}

// Size one column from the scroll container and the other columns' defaults.
// The last column reaches the visible edge on first render; Aksel switches a
// resized column to a fixed width and lets the table overflow when needed.
export function fitGridColumn(columns, id, reservedWidth = 0) {
  const otherWidths = columns.reduce((sum, column) => sum + (column.id === id ? 0 : columnWidth(column)), 0);
  return columns.map(column => column.id === id ? {
    ...column,
    width: {
      ...column.width,
      defaultValue: `max(${columnWidth(column) / 16}rem, calc(100cqi - ${otherWidths / 16}rem - ${reservedWidth + 1}px))`,
    },
  } : { ...column, width: column.width || { defaultValue: DEFAULT_COLUMN_WIDTH } });
}

export function fitLastColumn(columns, reservedWidth = 0) {
  const last = columns[columns.length - 1];
  return last ? fitGridColumn(columns, last.id, reservedWidth) : columns;
}

// Spread the space left over from fixed columns across the growable ones. Every
// flexible column starts at its default width and receives a share of what is
// left, so text-heavy columns stay wide while compact ones do not get stretched.
export function fitGridColumns(columns, reservedWidth = 0) {
  const growing = columns.filter(column => growWeight(column) > 0);
  if (!growing.length) return fitLastColumn(columns, reservedWidth);

  const fixedWidth = columns.reduce((sum, column) => sum + (growWeight(column) ? 0 : columnWidth(column)), 0);
  const minimumWidth = growing.reduce((sum, column) => sum + columnWidth(column), 0);
  const totalWeight = growing.reduce((sum, column) => sum + growWeight(column), 0);
  return columns.map(column => {
    const weight = growWeight(column);
    if (!weight) return column;
    const share = weight / totalWeight;
    const minimum = columnWidth(column);
    // minimum + (available - minimumWidth) * share, kept as a CSS expression so
    // the column adjusts with the viewport instead of at mount time.
    const offset = (minimum - minimumWidth * share) / 16;
    const shift = `${offset < 0 ? "-" : "+"} ${Math.abs(offset)}rem`;
    const width = `max(${minimum / 16}rem, calc((100cqi - ${(fixedWidth + reservedWidth + 1) / 16}rem) * ${share} ${shift}))`;
    return { ...column, width: { ...column.width, defaultValue: width } };
  });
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

export function FilterableGrid({ label, query, onQueryChange, filters, batchBar, tableProps = {}, columns, className = "", ...gridProps }) {
  const filterLabel = `Filter ${label.toLowerCase()}`;
  const [settings, setSettings] = useState(() => readGridSettings(label, gridProps.defaultSettings));
  function updateSettings(next) {
    setSettings(next);
    writeGridSettings(label, next);
  }
  const selectionWidth = gridProps.selection && gridProps.selection.mode !== "none" ? ACTION_CELL_WIDTH : 0;
  const sizedColumns = tableProps.layout === "auto"
    ? columns
    : fitGridColumns(columns, (tableProps.detailsPanel ? ACTION_CELL_WIDTH : 0) + selectionWidth);
  return <DataGrid {...gridProps} settings={settings || undefined} onSettingsChange={updateSettings}
    columns={sizedColumns} className={`data-grid ${className}`.trim()}>
    <div className="toolbar">
      <Search className="search" size="small" variant="simple" label={filterLabel} hideLabel
        placeholder={filterLabel} clearButtonLabel="Clear filter" value={query} onChange={onQueryChange} />
      {filters && <div className="toolbar-filters">{filters}</div>}
      <div className="table-preferences">
        <DataGrid.Preferences aria-label={`Customize ${label.toLowerCase()} table`} fields={{columnDividers: false}}>Table settings</DataGrid.Preferences>
      </div>
    </div>
    {batchBar}
    <DataGrid.Table aria-label={label} {...tableProps} />
  </DataGrid>;
}
