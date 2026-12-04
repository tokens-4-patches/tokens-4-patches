const REFRESH_MS = 15000;
const $ = (id) => document.getElementById(id);
const cards = $("cards");
const empty = $("empty");
const error = $("error");
const freshness = $("freshness");
let failures = 0;
let lastOk = false;

function setFreshness(state) {
  freshness.classList.remove("pill-wait", "pill-ok", "pill-stale");
  freshness.classList.add(state === "live" ? "pill-ok" : state === "offline" ? "pill-stale" : "pill-wait");
  freshness.textContent = state === "reconnecting" ? "reconnecting…" : state;
}

function render(repos) {
  cards.replaceChildren();
  for (const repo of repos) {
    if (typeof repo !== "string") continue;
    const node = $("card-tpl").content.firstElementChild.cloneNode(true);
    node.querySelector(".repo").textContent = repo;
    const badge = node.querySelector(".badge");
    badge.classList.add("running");
    badge.textContent = "running";
    cards.append(node);
  }
  empty.hidden = cards.children.length > 0;
}

function renderSpend(pool, spend, running) {
  const container = $("spend-cards");
  const message = $("spend-empty");
  container.replaceChildren();
  const poolAvailable = Array.isArray(pool);
  const spendAvailable = Array.isArray(spend);
  $("pool-warning").hidden = poolAvailable;
  const projects = new Set(poolAvailable ? pool.filter(repo => typeof repo === "string") : []);
  const inPool = new Set(projects);
  const costs = new Map();
  if (spendAvailable) {
    for (const entry of spend) {
      if (!entry || typeof entry.repo !== "string" || typeof entry.estimated_usd !== "number" || !Number.isFinite(entry.estimated_usd)) continue;
      projects.add(entry.repo);
      costs.set(entry.repo, entry.estimated_usd);
    }
  }
  for (const repo of running) if (typeof repo === "string") projects.add(repo);
  for (const repo of [...projects].sort()) {
    const node = $("card-tpl").content.firstElementChild.cloneNode(true);
    node.querySelector(".repo").textContent = repo;
    const badge = node.querySelector(".badge");
    badge.textContent = poolAvailable ? (inPool.has(repo) ? "in pool" : "not in pool") : "pool unknown";
    const cost = document.createElement("div");
    cost.className = "card-foot";
    cost.textContent = !spendAvailable ? "Spend unavailable" : costs.has(repo)
      ? `Estimated spend: $${costs.get(repo).toFixed(4)}` : "No recorded spend";
    node.append(cost);
    container.append(node);
  }
  message.textContent = spendAvailable ? "No projects or recorded spend yet." : "No projects to show; spend data is unavailable.";
  message.hidden = container.children.length > 0;
}

async function refresh() {
  try {
    const response = await fetch("/status.json", { cache: "no-store" });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const data = await response.json();
    if (!Array.isArray(data.running)) throw new Error("invalid status response");
    render(data.running);
    renderSpend(data.pool, data.spend_usd, data.running);
    lastOk = true;
    failures = 0;
    error.hidden = true;
    setFreshness("live");
  } catch (err) {
    console.error("status refresh failed", err);
    failures += 1;
    error.textContent = lastOk
      ? "Could not reach status.json. Showing the last known snapshot."
      : "Could not reach status.json. Retrying shortly.";
    error.hidden = failures < 2;
    setFreshness(failures < 2 ? "reconnecting" : "offline");
  }
}

refresh();
setInterval(refresh, REFRESH_MS);
