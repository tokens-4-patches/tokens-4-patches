import React, { useCallback, useEffect, useState } from "react";
import { Alert, BodyShort, Button, Dialog, Heading, Link, Provider, Tag } from "@navikt/ds-react";
import { MoonIcon, SunIcon } from "@navikt/aksel-icons";
import { CartesianGrid, Legend, Line, LineChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import Markdown from "react-markdown";
import remarkGfm from "remark-gfm";
import { CodeBlock } from "./code";
import { en } from "@navikt/ds-react/locales";
import "@navikt/ds-css";
import "./theme.css";

// Aksel v8 switches themes with the `light` and `dark` classes, normally on
// <html>. Follow the system preference until the operator picks one.
const themeKey = "t4p-theme";
const themeQuery = "(prefers-color-scheme: dark)";

function systemTheme() {
  return typeof window !== "undefined" && window.matchMedia(themeQuery).matches ? "dark" : "light";
}

function storedTheme() {
  try {
    const saved = localStorage.getItem(themeKey);
    return saved === "dark" || saved === "light" ? saved : null;
  } catch { return null; }
}

function applyTheme(theme) {
  if (typeof document === "undefined") return;
  const root = document.documentElement;
  root.classList.remove("light", "dark");
  root.classList.add(theme);
}

const initialTheme = storedTheme() || systemTheme();
applyTheme(initialTheme);

function useTheme() {
  const [theme, setTheme] = useState(initialTheme);
  useEffect(() => {
    applyTheme(theme);
    if (storedTheme()) return;
    const media = window.matchMedia(themeQuery);
    const follow = event => setTheme(event.matches ? "dark" : "light");
    media.addEventListener("change", follow);
    return () => media.removeEventListener("change", follow);
  }, [theme]);
  function toggle() {
    const next = theme === "dark" ? "light" : "dark";
    try { localStorage.setItem(themeKey, next); } catch {}
    setTheme(next);
  }
  return { theme, toggle };
}

function ThemeToggle({ theme, toggle }) {
  const dark = theme === "dark";
  return <Button className="theme-toggle" size="small" variant="tertiary"
    icon={dark ? <SunIcon aria-hidden/> : <MoonIcon aria-hidden/>}
    title={dark ? "Switch to the light theme" : "Switch to the dark theme"}
    aria-label={dark ? "Switch to the light theme" : "Switch to the dark theme"}
    onClick={toggle}/>;
}

export function Shell({ area, children }) {
  const { theme, toggle } = useTheme();
  const statusLink = typeof location !== "undefined" && location.protocol === "https:" && location.port === "8443"
    ? `https://${location.hostname}/` : null;
  // Aksel defaults to Norwegian text ("Legg til …" in pickers, "Lukk" in dialogs).
  return <Provider locale={en}><div className="site-shell">
    <header><div className="header-inner">
      <a className="brand" href="/">tokens/4/patches</a>
      <div className="header-side">
        {area === "status" && <span className="edition">Public status</span>}
        {area !== "status" && <nav className="site-nav" aria-label="Admin navigation">
          <a href="/" aria-current={area === "admin" ? "page" : undefined}>Targets</a>
          <a href="/findings.html" aria-current={area === "findings" ? "page" : undefined}>Findings</a>
          {statusLink && <a href={statusLink}>Public status</a>}
        </nav>}
        <ThemeToggle theme={theme} toggle={toggle}/>
      </div>
    </div></header>
    <main className="main-content">{children}</main>
    <footer className="site-footer"><a href="https://github.com/tokens-4-patches/tokens-4-patches" target="_blank" rel="noreferrer noopener">View source on GitHub</a></footer>
  </div></Provider>;
}

/** GitHub-flavoured markdown, rendered as React elements (raw HTML stays inert). */
export function MarkdownText({ children, className = "" }) {
  if (!children) return null;
  return <div className={`markdown ${className}`.trim()}>
    <Markdown remarkPlugins={[remarkGfm]} components={{
      a: ({ node, ...props }) => <a {...props} target="_blank" rel="noreferrer noopener"/>,
      // Fenced blocks arrive as <pre><code class="language-…">. Replace the
      // pair with one highlighted block so a diff can colour individual rows.
      pre: ({ children }) => {
        const code = React.Children.toArray(children).find(React.isValidElement);
        if (!code) return <pre>{children}</pre>;
        const match = /(?:^|\s)language-([^\s]+)/.exec(code.props.className || "");
        return <CodeBlock language={match && match[1]} code={childText(code.props.children).replace(/\n$/, "")}/>;
      },
    }}>{String(children)}</Markdown>
  </div>;
}

function childText(value) {
  if (value === null || value === undefined || typeof value === "boolean") return "";
  if (typeof value === "string" || typeof value === "number") return String(value);
  if (Array.isArray(value)) return value.map(childText).join("");
  return React.isValidElement(value) ? childText(value.props.children) : "";
}

export function PageIntro({ title, description, action, className = "" }) {
  return <div className={`page-intro ${className}`}><div className="page-intro-main">{title && <Heading level="1" size="xlarge">{title}</Heading>}{description && <BodyShort className="intro-text">{description}</BodyShort>}</div>{action}</div>;
}

export function Panel({ title, description, children, className = "", action }) {
  return <section className={`panel ${className}`}>
    {(title || description || action) && <div className="panel-heading"><div>{title && <Heading level="2" size="medium">{title}</Heading>}{description && <BodyShort className="muted">{description}</BodyShort>}</div>{action}</div>}
    {children}
  </section>;
}

export function Notice({ message }) {
  return message ? <Alert variant={message.error ? "error" : "success"} size="small" role="status">{message.text}</Alert> : null;
}

/**
 * Promise-based confirmation using the design system's Dialog instead of the
 * browser's confirm(). Render the returned dialog beside the control.
 *
 *   const [confirm, confirmDialog] = useConfirmDialog();
 *   if (await confirm({title: "Remove ...", danger: true})) remove();
 *   return <>{...}{confirmDialog}</>;
 */
export function useConfirmDialog() {
  const [request, setRequest] = useState(null);
  const confirm = useCallback(options => new Promise(resolve => setRequest({...options, resolve})), []);
  function finish(result) {
    if (!request) return;
    request.resolve(result);
    setRequest(null);
  }
  const dialog = request ? <Dialog open onOpenChange={open => {if (!open) finish(false);}}>
    <Dialog.Popup>
      <Dialog.Header><Dialog.Title>{request.title}</Dialog.Title>
        {request.description && <Dialog.Description>{request.description}</Dialog.Description>}
      </Dialog.Header>
      <Dialog.Footer>
        <Button variant="secondary" onClick={() => finish(false)}>{request.cancelLabel || "Cancel"}</Button>
        <Button variant={request.danger ? "danger" : "primary"} onClick={() => finish(true)}>
          {request.confirmLabel || "Continue"}
        </Button>
      </Dialog.Footer>
    </Dialog.Popup>
  </Dialog> : null;
  return [confirm, dialog];
}

export function ExternalLink({ href, children }) {
  return <Link href={href} target="_blank" rel="noreferrer noopener">{children}</Link>;
}

const usd = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD" });
const compact = new Intl.NumberFormat("en-US", { notation: "compact", maximumFractionDigits: 1 });
const COLORS = ["#1f6feb", "#0f766e", "#b45309", "#7c3aed", "#be123c", "#0369a1", "#4d7c0f", "#a21caf"];
export const formatUsd = amount => usd.format(amount);
const formatTokens = value => compact.format(value || 0);
const DATE_ONLY = /^\d{4}-\d{2}-\d{2}$/;

function isDateOnly(value) {
  return typeof value === "string" && DATE_ONLY.test(value.trim());
}

function timestampDate(value) {
  if (value instanceof Date) return value;
  if (typeof value === "number") return new Date(value);
  const text = String(value ?? "").trim();
  if (DATE_ONLY.test(text)) {
    // Date-only fields such as a finding's created_at have no instant. Parse
    // them as a local calendar date so midnight UTC does not become 01:00 in
    // the operator's timezone.
    const [year, month, day] = text.split("-").map(Number);
    return new Date(year, month - 1, day);
  }
  return new Date(text);
}

/** Local, human-readable text and the matching ISO instant for a timestamp.
 *
 * Short is the default: same-year values omit the year and include a local
 * date and time, while date-only values stay date-only. Pass `full` for the
 * longer localized date/time.
 */
export function timestampText(value, options = {}) {
  const date = timestampDate(value);
  if (Number.isNaN(date.getTime())) return String(value ?? "");
  const sameYear = date.getFullYear() === new Date().getFullYear();
  if (isDateOnly(value)) {
    return date.toLocaleDateString(undefined, {
      year: sameYear ? undefined : "numeric",
      month: "short",
      day: "numeric",
    });
  }
  if (options.full) {
    return date.toLocaleString(undefined, {
      dateStyle: options.dateStyle || "medium",
      timeStyle: options.timeStyle || "short",
    });
  }
  return date.toLocaleString(undefined, {
    year: sameYear ? undefined : "numeric",
    month: "short",
    day: "numeric",
    hour: "numeric",
    minute: "2-digit",
  });
}

export function Timestamp({ value, children, className = "", ...options }) {
  const date = timestampDate(value);
  if (Number.isNaN(date.getTime())) {
    return <span className={className}>{children ?? String(value ?? "")}</span>;
  }
  const iso = isDateOnly(value) ? value.trim() : date.toISOString();
  return <time className={`timestamp ${className}`.trim()} dateTime={iso} title={iso} style={{ fontVariantNumeric: "tabular-nums" }}>
    {children ?? timestampText(value, options)}
  </time>;
}

// Review, finding and patch states share a small vocabulary so tables and
// detail panels do not grow separate colour mappings.
const STATUS_TONES = {
  open: "info", submitted: "success", in_flight: "info", uncertain: "warning",
  blocked: "danger", irrelevant: "neutral", not_applicable: "neutral",
  PENDING: "warning", CONFIRMED: "success", EXPLOITED: "danger",
  REJECTED: "neutral", DUPLICATE: "neutral",
  Pending: "warning", Confirmed: "success", Exploited: "danger",
  Rejected: "neutral", Duplicate: "neutral",
  draft: "info", published: "success", closed: "neutral",
  preparing: "info", proposal_ready: "info", needs_review: "warning",
  retryable_error: "warning", revision_failed: "danger", revising: "info",
  publishing: "info", pull_request_opened: "info", pull_request_merged: "success",
  pull_request_closed: "neutral", advisory_closed: "neutral",
};

export function StatusTag({ value, label, tone, size = "small", className = "" }) {
  return <Tag size={size} variant="moderate" data-color={tone || STATUS_TONES[value] || "neutral"}
    className={className}>{label || value || "Unknown"}</Tag>;
}

function UsageTooltip({ active, payload, metric }) {
  if (!active || !payload?.length) return null;
  const row = payload[0].payload;
  const items = payload.filter(item => Number(item.value) > 0);
  if (!items.length) return null;
  return <div className="usage-tooltip">
    <strong><Timestamp value={row.ts * 1000}/></strong>
    <ul>{items.map(item => {
      const detail = row.details[item.dataKey];
      return <li key={item.dataKey}>
        <span className="usage-dot" style={{ background: item.color }}/>
        <span className="usage-tooltip-model">{item.name}</span>
        <strong>{metric === "tokens" ? `${formatTokens(detail.tokens)} tokens` : formatUsd(detail.estimated_usd)}</strong>
        <small>{detail.input.toLocaleString()} in · {detail.output.toLocaleString()} out · {detail.reasoning.toLocaleString()} reasoning · {detail.cache_read.toLocaleString()} cache read</small>
      </li>;
    })}</ul>
  </div>;
}

function UsageDialog({ close }) {
  const [usage, setUsage] = useState(null);
  const [error, setError] = useState("");
  const [metric, setMetric] = useState("tokens");
  useEffect(() => {
    let active = true;
    fetch("/usage.json", { cache: "no-store" })
      .then(response => response.ok ? response.json() : Promise.reject(new Error(`HTTP ${response.status}`)))
      .then(data => { if (active) setUsage(data); })
      .catch(err => { if (active) setError(err.message); });
    return () => { active = false; };
  }, []);
  const rows = [];
  if (usage?.points) {
    const byTime = new Map();
    for (const point of usage.points) {
      let row = byTime.get(point.ts);
      if (!row) { row = { ts: point.ts, details: {} }; byTime.set(point.ts, row); }
      row[point.model] = metric === "tokens" ? point.tokens : point.estimated_usd;
      row.details[point.model] = point;
    }
    rows.push(...[...byTime.values()].sort((a, b) => a.ts - b.ts));
  }
  const timeTick = value => timestampText(value * 1000);
  const valueTick = value => metric === "tokens" ? formatTokens(value) : `$${Number(value).toFixed(value < 0.1 ? 3 : 2)}`;
  return <Dialog open onOpenChange={open => { if (!open) close(); }}>
    <Dialog.Popup position="fullscreen" className="usage-dialog">
      <Dialog.Header>
        <Dialog.Title>Usage over time</Dialog.Title>
        <Dialog.Description>Token use and estimated cost by model. Subscription plans allocate their monthly fee from recorded usage; OpenRouter uses its recorded cost. Workspace and project names stay private.</Dialog.Description>
      </Dialog.Header>
      <Dialog.Body className="usage-dialog-body">
        {error && <Alert variant="error">Usage could not be loaded: {error}</Alert>}
        {!usage && !error && <BodyShort>Loading usage…</BodyShort>}
        {usage && <>
          <div className="usage-toolbar">
            <dl className="usage-summary">
              <div><dt>Tokens</dt><dd>{formatTokens(usage.totals?.tokens)}</dd></div>
              <div><dt>Estimated cost</dt><dd>{formatUsd(usage.totals?.estimated_usd || 0)}</dd></div>
            </dl>
            <div className="usage-toggle" role="group" aria-label="Graph metric">
              <Button size="small" variant={metric === "tokens" ? "primary" : "secondary"} onClick={() => setMetric("tokens")}>Tokens</Button>
              <Button size="small" variant={metric === "estimated" ? "primary" : "secondary"} onClick={() => setMetric("estimated")}>Estimated cost</Button>
            </div>
          </div>
          {rows.length && usage.models?.length ? <div className="usage-chart">
            <ResponsiveContainer width="100%" height="100%">
              <LineChart data={rows} margin={{ top: 8, right: 24, bottom: 8, left: 8 }}>
                <CartesianGrid strokeDasharray="3 3" vertical={false}/>
                <XAxis dataKey="ts" type="number" scale="time" domain={["dataMin", "dataMax"]} tickFormatter={timeTick} minTickGap={36}/>
                <YAxis width={64} tickFormatter={valueTick} allowDecimals={metric === "estimated"}/>
                <Tooltip content={<UsageTooltip metric={metric}/>}/>
                <Legend wrapperStyle={{ fontSize: 12 }}/>
                {usage.models.map((model, index) => <Line key={model.id} type="monotone" dataKey={model.id} name={model.id}
                  stroke={COLORS[index % COLORS.length]} strokeWidth={2} dot={false} activeDot={{ r: 4 }} isAnimationActive={false}/>)}
              </LineChart>
            </ResponsiveContainer>
          </div> : <BodyShort className="muted">No recorded usage yet.</BodyShort>}
          <BodyShort size="small" className="muted">Z.AI and OpenCode Go usage are estimated from each plan's published allowance and the recorded input, cache and output mix. OpenRouter uses its recorded cost.</BodyShort>
        </>}
      </Dialog.Body>
    </Dialog.Popup>
  </Dialog>;
}

export function SpendTotal({ amount, loading }) {
  const [open, setOpen] = useState(false);
  return <>
    <button type="button" className="spend-total spend-total-button" onClick={() => setOpen(true)} aria-haspopup="dialog">
      <span className="spend-label">Estimated total spend</span>
      <span className="spend-amount">{loading ? "Loading" : Number.isFinite(amount) ? formatUsd(amount) : "Unavailable"}</span>
      <span className="spend-note">Recorded provider usage · View graph</span>
    </button>
    {open && <UsageDialog close={() => setOpen(false)}/>}
  </>;
}
