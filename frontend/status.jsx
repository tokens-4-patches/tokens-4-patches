import React, { useEffect, useState } from "react";
import { createRoot } from "react-dom/client";
import { Alert, BodyShort, Heading } from "@navikt/ds-react";
import { Shell, PageIntro, Panel, SpendTotal, formatUsd } from "./shared";
import { compareGridRows, FilterableGrid, gridDefaults } from "./grid";

const projectKey = item => item.repo;
const columns = [
  { id: "repo", header: "Project", isRowHeader: true, isSortable: true, bodyCell: item => item.repo },
  { id: "position", header: "Scan order", isSortable: true, align: "right", bodyCell: item => item.order },
  { id: "cost", header: "Estimated spend", isSortable: true, align: "right", bodyCell: item => item.cost == null ? item.spendAvailable ? "No recorded spend" : "Unavailable" : formatUsd(item.cost) },
];
const defaultSettings = gridDefaults(columns);

function Working({ children }) {
  return <span className="working"><span className="spinner" aria-hidden="true" />{children}</span>;
}

function remainingText(remaining) {
  if (remaining <= 0) return "0h 0m 0s";
  if (remaining >= 86400) return `${Math.floor(remaining / 86400)}d ${Math.floor((remaining % 86400) / 3600)}h`;
  if (remaining >= 3600) return `${Math.floor(remaining / 3600)}h ${Math.floor((remaining % 3600) / 60)}m`;
  if (remaining >= 60) return `${Math.floor(remaining / 60)}m ${remaining % 60}s`;
  return `${remaining}s`;
}

function NextScan({ timestamp, runningNow }) {
  const [now, setNow] = useState(Date.now);
  const known = Number.isFinite(timestamp) && !runningNow;
  useEffect(() => {
    setNow(Date.now());
    if (!known || Date.now() >= timestamp) return;
    const timer = setInterval(() => {
      const current = Date.now();
      setNow(current);
      if (current >= timestamp) clearInterval(timer);
    }, 1000);
    return () => clearInterval(timer);
  }, [timestamp, known]);

  const remaining = runningNow ? 0 : known ? Math.max(0, Math.ceil((timestamp - now) / 1000)) : 0;
  const next = known ? new Date(timestamp) : null;
  const iso = next?.toISOString();
  return <BodyShort size="small" className="muted scan-note" role="timer" aria-label="Time until the next scan"
    title={runningNow ? "A new scan starts after the current run finishes" : undefined}>
    Next scan in <strong>{remainingText(remaining)}</strong>
    {next && remaining > 0 && <>{" · "}<time dateTime={iso} title={iso}>{next.toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" })}</time></>}
  </BodyShort>;
}

function ScanSchedule({ cycle, running, loading, loaded, stale }) {
  const status = cycle?.status;
  const next = Number.isFinite(cycle?.next_run) ? cycle.next_run * 1000 : NaN;
  const scheduled = Number.isFinite(new Date(next).getTime());
  const queued = Array.isArray(cycle?.queue)
    ? cycle.queue.filter(repo => typeof repo === "string" && !running.includes(repo))
    : null;
  const upcoming = queued?.slice(0, 5) || [];
  const more = queued ? queued.length - upcoming.length : 0;
  const message = status === "disabled" ? "Automatic scanning is off."
    : status === "offline" ? "The scheduler is offline."
    : queued === null ? "The queue is unavailable."
    : status === "running" ? "No further public projects in this scan."
    : status === "waiting" ? "No public projects are queued."
    : "The queue is unavailable.";

  return <div className="scan-overview">
    <div className="scan-activity">
      <section>
        <Heading level="2" size="medium">{stale ? "Running at last update" : "Running now"}</Heading>
        {running.length ? <ul className="scan-list" role="list">{running.map(repo => <li key={repo}>{stale ? repo : <Working>{repo}</Working>}</li>)}</ul>
          : <BodyShort className="muted">{loaded ? "No public projects running." : loading ? <Working>Checking activity</Working> : "Activity unavailable."}</BodyShort>}
      </section>
    </div>
    <section className="scan-schedule">
      <Heading level="2" size="medium">Coming up</Heading>
      {upcoming.length ? <>
        <ol className="scan-list scan-upcoming" aria-label="Projects coming up">{upcoming.map(repo => <li key={repo}>{repo}</li>)}</ol>
        {more > 0 && <BodyShort size="small" className="muted">and {more} more</BodyShort>}
      </> : <BodyShort className="muted">{loading ? <Working>Checking the queue</Working> : loaded ? message : "The queue is unavailable."}</BodyShort>}
      {(scheduled || status === "running") && <NextScan timestamp={next} runningNow={status === "running"} />}
      {status === "running" && upcoming.length > 0 && <BodyShort size="small" className="muted scan-note">These start as running projects finish.</BodyShort>}
    </section>
  </div>;
}

function StatusPage() {
  const [data, setData] = useState(null);
  const [failures, setFailures] = useState(0);
  const [query, setQuery] = useState("");
  const [sortOrder, setSortOrder] = useState([{ columnId: "position", direction: "asc" }]);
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
    const timer = setInterval(refresh, 15000);
    return () => { active = false; clearInterval(timer); };
  }, []);
  const poolAvailable = Array.isArray(data?.pool), spendAvailable = Array.isArray(data?.spend_usd);
  const pool = new Set(poolAvailable ? data.pool.filter(repo => typeof repo === "string") : []);
  const running = (data?.running || []).filter(repo => pool.has(repo));
  const costs = new Map();
  if (spendAvailable) for (const entry of data.spend_usd) if (entry && typeof entry.repo === "string" && typeof entry.estimated_usd === "number" && Number.isFinite(entry.estimated_usd)) costs.set(entry.repo, entry.estimated_usd);
  const filter = query.trim().toLowerCase();
  const queue = data?.cycle?.queue;
  const positions = new Map();
  if (Array.isArray(queue)) {
    queue.filter(repo => pool.has(repo)).forEach((repo, index) => {
      if (!positions.has(repo)) positions.set(repo, []);
      positions.get(repo).push(index + 1);
    });
  }
  const noPosition = Array.isArray(queue) || data?.cycle?.status === "disabled" ? "Not queued" : "Unavailable";
  const rows = [...pool].filter(repo => repo.toLowerCase().includes(filter))
    .map(repo => ({ repo, cost: costs.get(repo), spendAvailable, position: positions.get(repo)?.[0],
      order: positions.get(repo)?.join(", ") ?? noPosition }));
  rows.sort((a, b) => compareGridRows(a, b, sortOrder, item => item, projectKey));
  const total = data && "total_spend_usd" in data ? data.total_spend_usd
    : spendAvailable ? [...costs.values()].reduce((sum, cost) => sum + cost, 0) : null;
  const loading = !data && failures < 2;
  return <Shell area="status">
    <PageIntro title="Project activity" description="Running work and recorded usage across the project pool." className="status-intro" action={<SpendTotal amount={total} loading={loading} />} />
    {failures >= 2 && <Alert variant="warning">{data ? "Status could not be refreshed. Showing the last update." : "Status unavailable. Retrying shortly."}</Alert>}
    <ScanSchedule cycle={data?.cycle} running={running} loading={loading} loaded={Boolean(data)} stale={failures >= 2} />
    <Panel title="Projects">
      {data && !poolAvailable && <Alert variant="warning" size="small">Project pool is unavailable.</Alert>}
      <FilterableGrid label="Projects" data={rows} columns={columns} getRowId={projectKey} defaultSettings={defaultSettings}
        query={query} onQueryChange={setQuery} isLoading={loading}
        tableProps={{ layout: "auto", sorting: { sortOrder, onSortOrderChange: setSortOrder },
          loadingContent: { variant: "content", content: <Working>Loading projects</Working> },
          emptyContent: !data ? "Projects unavailable." : pool.size ? "No matching projects." : "No projects to show." }} />
    </Panel>
  </Shell>;
}
createRoot(document.getElementById("root")).render(<StatusPage />);
