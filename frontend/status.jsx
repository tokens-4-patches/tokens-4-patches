import React, { useEffect, useState } from "react";
import { createRoot } from "react-dom/client";
import { Alert, BodyShort, Heading } from "@navikt/ds-react";
import { Shell, PageIntro, Panel, SpendTotal, Timestamp, formatUsd } from "./shared";
import { compareGridRows, FilterableGrid, gridDefaults } from "./grid";
import { sortFromParam, sortParam, useListQuery } from "./query";

const projectKey = item => item.repo;
const columns = [
  { id: "repo", header: "Project", isRowHeader: true, isSortable: true, width: { defaultValue: 320, grow: 1 }, bodyCell: item => item.repo },
  { id: "position", header: "Scan order", isSortable: true, align: "right", width: { defaultValue: 160 }, bodyCell: item => item.order },
  { id: "cost", header: "Estimated spend", isSortable: true, align: "right", width: { defaultValue: 200 }, bodyCell: item => item.private ? "Hidden" : item.cost == null ? item.spendAvailable ? "No recorded spend" : "Unavailable" : formatUsd(item.cost) },
];
const defaultSettings = gridDefaults(columns);

function Working({ children }) {
  return <span className="working"><span className="spinner" aria-hidden="true" />{children}</span>;
}

function NextScan({ cycle, loading, loaded, active }) {
  const status = cycle?.status;
  const running = status === "running";
  const next = !running && status === "waiting" && Number.isFinite(cycle.next_run) ? cycle.next_run * 1000 : NaN;
  const scheduled = Number.isFinite(new Date(next).getTime());
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    setNow(Date.now());
    if (!scheduled || Date.now() >= next) return;
    const timer = setInterval(() => {
      const current = Date.now();
      setNow(current);
      if (current >= next) clearInterval(timer);
    }, 1000);
    return () => clearInterval(timer);
  }, [next, scheduled]);

  const remaining = scheduled ? Math.max(0, Math.ceil((next - now) / 1000)) : 0;
  const units = [
    ["Days", Math.floor(remaining / 86400)],
    ["Hours", Math.floor(remaining / 3600) % 24],
    ["Minutes", Math.floor(remaining / 60) % 60],
    ["Seconds", remaining % 60],
  ];
  const note = loading && !loaded ? "Loading schedule"
    : status === "disabled" ? (active ? "Automatic scanning is off. The current manual run continues."
      : "Automatic scanning is off.")
    : running || active ? "Starts after the current scan finishes."
    : !loaded ? "Schedule unavailable."
    : !scheduled ? (status === "offline" ? "The scheduler is offline." : "Schedule unavailable.")
    : remaining ? <>Scheduled for <Timestamp value={next}/></>
    : "Due now.";
  return <div className="cycle-timing">
    <div className="scan-countdown" role="timer" aria-label="Time until next scan">
      {units.map(([label, value]) => (label !== "Days" || value > 0) && (
        <span className="countdown-unit" key={label}>
          <span className="countdown-value">{label === "Days" ? value : String(value).padStart(2, "0")}</span>{" "}
          <span className="countdown-label">{label}</span>
        </span>
      ))}
    </div>
    <BodyShort size="small" className="muted">{note}</BodyShort>
  </div>;
}

function ScanSchedule({ cycle, running, hiddenRunning, loading, loaded, stale }) {
  return <div className="scan-overview">
    <div className="scan-activity">
      <section aria-live="polite">
        <Heading level="2" size="medium">{stale ? "Scanning at last update" : "Scanning now"}</Heading>
        {running.length || hiddenRunning ? <ul className="scan-list" role="list">
            {running.map(repo => <li key={repo}>{stale ? repo : <Working>{repo}</Working>}</li>)}
            {hiddenRunning && <li key="private">{stale ? "Private project" : <Working>Private project</Working>}</li>}
          </ul>
          : <BodyShort className="muted">{loaded ? "No public projects are scanning." : loading ? <Working>Checking scan activity</Working> : "Scan activity unavailable."}</BodyShort>}
      </section>
    </div>
    <section className="scan-schedule">
      <Heading level="2" size="medium">Next scan</Heading>
      <NextScan cycle={cycle} loading={loading} loaded={loaded} active={running.length > 0 || hiddenRunning}/>
    </section>
  </div>;
}

function StatusPage() {
  const [data, setData] = useState(null);
  const [failures, setFailures] = useState(0);
  const defaultSort = [{ columnId: "position", direction: "asc" }];
  const [view, setView] = useListQuery();
  const query = view.q || "";
  const sortOrder = sortFromParam(view.sort) || defaultSort;
  const hidden = data?.hidden;
  const hiddenRunning = Boolean(hidden?.running);
  const live = data?.cycle?.status === "running" || (Array.isArray(data?.running) && data.running.length > 0) || hiddenRunning;
  useEffect(() => {
    let active = true;
    async function refresh() {
      try {
        const response = await fetch("/status.json", { cache: "no-store" });
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        const next = await response.json();
        if (!Array.isArray(next.running)) throw new Error("Invalid status response");
        if (active) { setData(next); setFailures(0); }
      } catch (err) { console.error("status refresh failed", err); if (active) setFailures(n => n + 1); }
    }
    refresh();
    const timer = setInterval(refresh, live ? 5000 : 15000);
    return () => { active = false; clearInterval(timer); };
  }, [live]);
  const poolAvailable = Array.isArray(data?.pool), spendAvailable = Array.isArray(data?.spend_usd);
  const pool = new Set(poolAvailable ? data.pool.filter(repo => typeof repo === "string") : []);
  const running = (data?.running || []).filter(repo => pool.has(repo));
  const costs = new Map();
  if (spendAvailable) for (const entry of data.spend_usd) if (entry && typeof entry.repo === "string" && typeof entry.estimated_usd === "number" && Number.isFinite(entry.estimated_usd)) costs.set(entry.repo, entry.estimated_usd);
  const filter = query.trim().toLowerCase();
  const queue = data?.cycle?.queue;
  const runningSet = new Set(running);
  const positions = new Map();
  if (Array.isArray(queue)) {
    let next = runningSet.size;
    queue.filter(repo => pool.has(repo) && !runningSet.has(repo)).forEach(repo => {
      if (!positions.has(repo)) positions.set(repo, ++next);
    });
  }
  const disabled = data?.cycle?.status === "disabled";
  const rank = repo => runningSet.has(repo) ? 0 : positions.has(repo) ? positions.get(repo) : Number.POSITIVE_INFINITY;
  const order = repo => {
    if (runningSet.has(repo)) return "Running";
    if (positions.has(repo)) return `#${positions.get(repo)}`;
    if (!Array.isArray(queue)) return disabled ? "Not queued" : "Unavailable";
    return disabled ? "Not queued" : "Next cycle";
  };
  const rows = [...pool].filter(repo => repo.toLowerCase().includes(filter))
    .map(repo => ({ repo, cost: costs.get(repo), spendAvailable, position: rank(repo), order: order(repo) }));
  if (hidden?.total && (!filter || "private projects".includes(filter))) {
    rows.push({ repo: "Private projects", private: true, cost: null, spendAvailable: false,
      position: Number.POSITIVE_INFINITY,
      order: hidden.running ? "Running" : hidden.queued ? "Queued" : "Hidden" });
  }
  rows.sort((a, b) => compareGridRows(a, b, sortOrder, item => item, projectKey));
  const total = data && "total_spend_usd" in data ? data.total_spend_usd
    : spendAvailable ? [...costs.values()].reduce((sum, cost) => sum + cost, 0) : null;
  const loading = !data && failures < 2;
  return <Shell area="status">
    <PageIntro className="status-intro" action={<SpendTotal amount={total} loading={loading} />}
      description="Self-hosted bug hunting: scan repositories, validate and review findings, prepare patches, and draft GitHub advisories."
      title={<img className="status-art" src="/t4p.png" width="460" height="460" alt="tokens/4/patches — a magnifying glass finding a bug"/>} />
    {failures >= 2 && <Alert variant="warning">{data ? "Status could not be refreshed. Showing the last update." : "Status unavailable. Retrying shortly."}</Alert>}
    <ScanSchedule cycle={data?.cycle} running={running} hiddenRunning={hiddenRunning} loading={loading} loaded={Boolean(data)} stale={failures >= 2} />
    <Panel title="Projects" description={hidden?.total ? "Private targets appear as one placeholder without their names, order or spend." : undefined}>
      {data && !poolAvailable && <Alert variant="warning" size="small">Project pool is unavailable.</Alert>}
      <FilterableGrid label="Projects" data={rows} columns={columns} getRowId={projectKey} defaultSettings={defaultSettings}
        query={query} onQueryChange={value => setView({q: value.trim() ? value : null})} isLoading={loading}
        tableProps={{ layout: "fixed", sorting: { sortOrder, onSortOrderChange: value => {
          const next = sortParam(value);
          setView({sort: next === sortParam(defaultSort) ? null : next});
        } }, loadingContent: { variant: "content", content: <Working>Loading projects</Working> },
          emptyContent: !data ? "Projects unavailable." : pool.size ? "No matching projects." : "No projects to show." }} />
    </Panel>
  </Shell>;
}
createRoot(document.getElementById("root")).render(<StatusPage />);
