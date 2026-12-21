# tokens-4-patches

Self-hosted dashboards and workers for scanning your own repositories for
vulnerabilities, reviewing the findings, and preparing patches for accepted
GitHub security advisories. A patch is based on a pinned commit and can be
published as a draft pull request in the advisory's temporary private fork.

> Use this tool only on repositories you own or are explicitly authorized to
> test.

## What it does

- **Public status page** — project pool, active scans, scan order and estimated spend.
- **Private admin dashboard** — targets, scan stages and models, findings, spend, GitHub access and per-target overrides.
- **Findings review** — search saved findings, preview the exact report or draft advisory, and send it to GitHub.
- **Patch worker** — prepare a fix from a validated finding, watch the advisory for maintainer feedback, revise the proposal, and optionally publish a draft PR.
- **One-command deploy** — builds the frontends, installs the worker and user services, and verifies the endpoints.

## Requirements

- Linux with Bash, Git, Python 3.11+, `curl`, `tar`, `sha256sum`, `flock` and a systemd user session.
- Docker, `git`, `rsync`, `make` and `python3-venv` for scanning, with the operator in the `docker` group.
- Internet access for the first build and runtime download.

## Install

On the host, run this from the checkout as the account that will operate the services:

```sh
./t4p deploy
```

Deploy builds the dashboards from the lockfile, reuses OpenCode 1.19.6 or downloads and verifies it for Linux x86-64 or ARM64, installs the app under `~/.local/share/tokens-4-patches`, and enables the user services. The scanner starts paused. Deploy checks each dashboard over HTTP and, where permitted, enables lingering so the services start at boot.

Run `t4p deploy` again from any directory after the first install. The launcher remembers the last checkout; run `./t4p deploy` from a new checkout to switch.

Tailscale is optional and only serves the public status view. In an interactive terminal, deploy offers to install it and keeps or creates a tailnet-only HTTPS route on port `8444`; it does not enable Funnel. The local dashboards work without Tailscale.

### Deploy options

| Option | Use |
| --- | --- |
| `--tailnet-required` | Fail if the tailnet route cannot be verified. |
| `--no-tailscale` | Leave network configuration alone. |
| `--prebuilt` | Use dashboard bundles already built in this checkout instead of rebuilding. |
| `--no-service` | Install the files without starting services or configuring Tailscale. |
| `--follow-logs` | Follow this deployment's systemd user-service logs. |
| `--with-runtime` | Force a fresh verified OpenCode runtime install. |

Use `t4p deploy --follow-logs` on the server, then try the dashboard action in a browser. Look for `admin.request` entries with the route, status, duration and request ID. Request bodies, credentials and query strings are excluded. If deployment fails while configuring or checking the services, it prints the available journal entries and exits.

## Dashboards

| View | Run manually | Service address |
| --- | --- | --- |
| Public project status | `t4p public-status --port 8767` | `http://127.0.0.1:8767/` |
| Private admin dashboard and findings | `t4p review` | `http://127.0.0.1:8766/` |
| Private patch status and operator guide | `t4p dashboard --brand 'Security Desk'` | `http://127.0.0.1:8765/` |
| Continuous scanner | `t4p scan` | No listener |

For a remote host, tunnel the private views over SSH, for example `ssh -N -L 8765:127.0.0.1:8765 user@host`, then open `http://127.0.0.1:8765/`. `T4P_DATA_ROOT` points a view at an existing deployment's data. A new installation has no projects, findings or saved jobs. When services use a non-default data root, apply the same `T4P_DATA_ROOT` systemd drop-in to the scanner, patch watcher and patch discovery services; otherwise the timer workers read the default state directory.

New targets start private and with **Autosubmit advisory** off; **Public listing** shows a target on the public status page. The **Autosubmit advisory** column is the per-target include/exclude switch for the global submission step, so the table shows at a glance which targets may create an automatic advisory. Restoring a removed target keeps its earlier choice. Removing a target keeps its records, while **Delete permanently** (offered only on a removed target) erases them from the host. **Run now** starts one target immediately, alongside any active run or cycle. **Entrypoint keys**, **Scanner stages**, **Patch settings** and **GitHub access** live under **Settings**.

**Estimated total spend** opens a usage graph with one line per `entrypoint/model`, switchable between tokens and cost. Every record keeps its token breakdown, entrypoint and model, so changing a cost formula recalculates old estimates. OpenRouter uses the cost OpenCode recorded. Subscription entrypoints use the rough monthly price and token allowance saved under **Entrypoint keys**; without those two numbers Z.AI falls back to list prices and OpenCode Go contributes tokens but no cost. The graph endpoint exposes only model IDs, timestamps, token counts and estimated costs.

**Z.AI Coding Plan** shows the subscription's 5-hour and weekly quota, the plan level and each window's reset time. The scanner service reads `GET https://api.z.ai/api/monitor/usage/quota/limit` with `ZAI_API_KEY` and saves the quota snapshot under `state/`; the review service only reads that cache, so the key never reaches the browser or the review process. **OpenCode Go** shows the rolling 5-hour, weekly and monthly percentages from `GET https://opencode.ai/inference/go/v1/usage`. The scanner refreshes both snapshots about once a minute.

To set your own admin token, add `ADMIN_TOKEN='your chosen token'` to `${XDG_CONFIG_HOME:-$HOME/.config}/tokens-4-patches/.env` (mode `0600`) and restart `tokens-4-patches-review.service`. A nonempty `ADMIN_TOKEN` in the service environment takes precedence; otherwise the generated `admin.token` in the same directory is used. For a tailnet-only proxy, route a separate HTTPS port to `127.0.0.1:8766` and set `T4P_REVIEW_HOST` to the exact external `hostname:port`.

## Scan repositories

The scanner runs [CodeCome](https://github.com/pruiz/CodeCome) on each target in `config/repos.txt`. It builds a Docker sandbox, then runs the selected phases:

1. Recon and sandbox setup.
2. Hypothesis: write candidate findings.
3. Counter-analysis: disprove or deduplicate candidates.
4. Validation inside the sandbox.
5. Exploit: build a proof of concept that shows the impact.
6. Reporting: write a local report under `runs/<target>/itemdb/`.

The dashboard adds one final step after CodeCome's six phases: **Submit to GitHub**.

| Task | Command |
| --- | --- |
| Scan one target now | `t4p run owner/repo "1 2 3"` |
| Build a workspace without running an agent | `t4p run owner/repo --prepare-only` |
| Scan every target once | `t4p cycle "1 2 3"` |
| Run the scheduler in the foreground | `t4p scan` |

`t4p run` uses the saved global phase selection when no phases are given. A target's own selection applies to automatic cycles and `t4p cycle`; phases given on the command line replace the selection for that run. A selection is always normalized to ascending phase order (1–6), because later phases depend on the output of earlier ones. A phase uses the target's model chain, then the global phase chain, then the default chain. Each chain is tried in the saved order when a model hits a provider quota, rate limit or entitlement error; any other failure stops the phase so a prompt bug does not burn the rest of the chain. Before a phase starts, the scanner checks that at least one of its models has a key.

The scheduler starts paused. Enable it under **Scanner stages**, or it runs no automatic cycles. It reads `config/schedule.json` every ten seconds and starts a cycle once the interval has elapsed; enabling it can start one immediately. **Pause scanner** stops new cycles while a running cycle finishes. **Targets at once** sets how many targets an automatic cycle runs in parallel (1–8). Dashboard **Run now** starts the same runner as `t4p run` as a transient user service, so it does not wait for the cycle queue; workspace and sandbox-port locks keep it from colliding with an active run. Within a cycle, every target is scanned once, least recently completed first; the history is kept in `state/findings.sqlite3`, so a restart continues with the targets the interrupted cycle did not reach instead of starting from the top of `config/repos.txt`.

Each target gets its own Docker Compose project name, so a second run cannot tear down another target's sandbox. A new sandbox also receives a free host port, used for both sides of its Compose mapping; an existing sandbox keeps the port its own scripts already use. The workspace also records the exact target commit, so findings can link back to the source they were based on; workspaces from older versions fall back to `HEAD`. The public status page shows the active target as **Running**, queued targets as **#N**, and targets that will wait for the next cycle as **Next cycle**.

Phases 4–6 cost the most, so start with phases 1–3 or a long interval to measure cost for your targets. If a cycle cannot start because a tool, Docker or the first phase's provider key is unavailable, it spends nothing and retries after ten minutes. The first run for each workspace creates a Python environment and installs CodeQL. CodeCome is cloned into the data root on first use and follows its upstream default branch.

If the scanner service cannot reach Docker, run `sudo bash bootstrap/docker_access.sh` on the host; it gives the operator socket access without restarting the user session.

If a restart interrupts a run, **Resume from phase N** in **Run details** continues from the interrupted phase with its saved selection, even after a later cycle completed. When the scanner starts with automatic scanning enabled, it only auto-queues interruptions since the last completed cycle; older ones stay available through that action.

## Related repositories

A target is still audited as one repository under `src/`, but many targets are not
self-contained: a frontend calls a backend, an app is fronted by an auth proxy,
or a service uses a shared library. **Overrides → Related repositories** (or
`config/relations.json`) records those edges. They are context for the agent,
not a second advisory target.

```json
{
  "aliases": {
    "ghcr.io/nais/wonderwall": "nais/wonderwall",
    "no.nav.security:token-validation-spring": "navikt/token-support"
  },
  "edges": [
    {
      "from": "navikt/innblikk-frontend",
      "to": "navikt/reops-innblikk-backend",
      "kind": "runtime-backend",
      "direction": "outbound",
      "validation": "static",
      "surfaces": ["/api/analytics", "/api/clickmap"]
    }
  ]
}
```

Edges are inferred from image names, package manifests, NAIS manifests and
other references to repositories that are already in the project pool, in the
declared graph or in `aliases`. Declared edges win over inferred ones, and a
dismissed inferred edge is remembered in `suppress`. That means the scanner
never auto-clones an arbitrary GitHub project found in a README.

At the start of each run, related repositories are shallow-cloned at their
current commit and extracted read-only under `context/<owner>/<name>/`. The
runner writes `itemdb/notes/related-repositories.md` and points the phase
prompt at it. The agent may read that context to check reachability, validation
and ownership, but `src/` remains the only tree that can produce findings. The
resolved commits are saved in `meta.json` and linked from the finding detail.

When a finding crosses a boundary, the agent marks it with `related_repos` and
`cross_repo`, and may add `suggested_owner` when the fix belongs in the related
repository. The scanned repository still owns the submission, advisory and
patch; the related repository is context only. This keeps one advisory per
repository and avoids filing a frontend finding against a backend nobody asked
the worker to patch.

For an edge that needs the other service actually running in phases 4–5, add a
`runtime` block. The dashboard offers a prebuilt image and port; compose files
are supported in the config file:

```json
{
  "from": "navikt/innblikk-frontend",
  "to": "navikt/reops-innblikk-backend",
  "kind": "runtime-backend",
  "validation": "compose",
  "runtime": { "mode": "image", "image": "ghcr.io/navikt/reops-innblikk-backend:latest", "port": 8080 }
}
```

The runner starts those services on a shared Docker network and connects the
target sandbox to it; the phase prompt gets the reachable URL. Nothing runs on
the host. If a service cannot start, validation continues with static context
only. Related repositories outside `config/repos.txt` are allowed as context,
but are never submitted to or patched automatically.

`T4P_CONTEXT_DEPTH` (default 1) limits how many relation hops become context,
`T4P_CONTEXT_MAX_REPOS` (default 12) caps the number of checkouts, and
`T4P_CONTEXT_HEALTH_TIMEOUT` (default 60 seconds) bounds the runtime-service
health wait. A compose edge uses `--no-build` unless `runtime.build` is true.

## Review and submit findings

Nothing reaches GitHub until it is sent. The submission step saves a preview for each eligible finding under `state/advisories/`, and the **Findings** page previews and sends a private report or draft advisory one finding at a time. Only a finding with a confirmed validation and saved evidence is eligible, and each finding is sent once. Turning off **Preview only (dry run)** lets the submission step send up to the saved number of reports per cycle without individual review.

**Submit to GitHub** is the global switch for automatic submission. When it is off, the runner skips the submission step, and the step itself refuses a live send even if it is invoked directly; a target override can only exclude a target, never enable submission. A dry run still writes local previews. The minimum severity and confidence selectors above the global switch default to **Medium** and **High**; a finding below either rating is skipped by automatic submission but can still be sent by hand from its detail view.

The Findings table separates CodeCome's scan result from our final GitHub step. **Scan result** is the scanner's outcome after counter-analysis and validation (`Pending`, `Confirmed`, `Exploited`, `Rejected`, `Duplicate`), and **Severity** and **Confidence** are its saved ratings. **GitHub** follows the finding from **Not submitted** through **Dismissed**, **Ready**, **Report created** or **Advisory created**, and then the advisory and pull request states (`Advisory draft`, `PR open`, `PR merged`, and so on). A rejected or duplicate finding is **Not eligible** and can never be submitted. The private review service keeps the saved advisory state current in the background, polling each submitted advisory about every ten minutes with conditional requests, so a published or closed advisory is picked up even after its patch job has stopped. Submission details appear in the expanded finding, and filters and search stay in the URL so the same list can be reloaded or shared.

The expanded finding links each listed file and `file:line` reference to the exact source at the commit the scan used, so a reviewer can check the claim without leaving the page. Rejected and duplicate findings also show **Why this was rejected** from the saved counter-analysis and validation result instead of only the summary.

**Ask about this finding** opens a conversation with a read-only finding agent that has the saved report and source snapshot. Ask it to explain the issue, simplify the summary, or reword the remediation idea. The agent defaults to the model that produced the finding and can be overridden in the dialog; conversations are saved per finding. A reworded **Summary** or **Remediation idea** is stored as a revision and shown by default, with **Show original** next to it. The manual submission flow uses the latest revision; **Apply revision to report** writes it back so automatic submission uses it too. The agent can read the report, evidence and source, but cannot edit them.

A manual submission from the dashboard starts the GitHub description with a short note that it was manually reviewed and submitted by a maintainer. Automatic threshold submissions keep their current text, so a repository can tell operator-reviewed reports from scanner-only ones.

A report that GitHub rejects is not retried for six hours, and an uncertain outcome waits to be reconciled on **Findings**. If GitHub rejects a report because private vulnerability reporting is disabled, the finding is marked **Blocked**. The worker checks `.github/SECURITY.md`, `SECURITY.md` and `docs/SECURITY.md` in the repository and its owner's `.github` repository. When a security policy exists, the finding shows the policy link and no public issue is opened. Otherwise, if issues are enabled, the worker opens one public, detail-free issue asking an admin to enable private vulnerability reporting. Preview the finding again after a channel is enabled; automatic submission does not retry blocked findings.

## Configure credentials

Set a key for each entrypoint whose models you use: `OPENROUTER_API_KEY` for OpenRouter, `ZAI_API_KEY` for the Z.AI Coding Plan and `OPENCODE_API_KEY` for OpenCode Go. Put them in your shell or in `${XDG_CONFIG_HOME:-$HOME/.config}/tokens-4-patches/.env` using Bash assignments (mode `0600`); the scanner service reads the file when it starts, so restart it after a change. You can also paste a key under **Settings → Entrypoint keys**; it is stored in the app's SQLite database and read by the scanner and patch worker only. An environment or `.env` value wins over a saved key, and neither ever reaches the browser. **Entrypoint keys** reports whether each key comes from the environment, the database or is missing.

An **entrypoint** is the outermost model source and the first segment of a model string: `openrouter`, `zai-coding-plan` or `opencode-go`. Reserve **provider** for the upstream author inside an OpenRouter id, such as `z-ai` in `z-ai/glm-5.4`. A model is `<entrypoint>/<model id>`, such as `openrouter/author/model`, `zai-coding-plan/glm-5.4` or `opencode-go/deepseek-v4.1-flash`. Model pickers save an ordered chain. **Settings → Default models** is shared by every scan phase without its own chain and by the patch worker. The scanner refreshes each entrypoint's model list about once a day into `state/model-catalog.json`; the dashboard reads only that cache. `t4p remediate` chooses `--model`, then the project patch override, then the shared default, then the older patch-only default, then `OPENROUTER_MODEL`, then the built-in model; it uses the first model in the saved chain.

**Settings → Provider access** limits which entrypoints may run and configures fallback models. Uncheck OpenRouter to stop using its pay-as-you-go API tokens. Keep OpenCode Go and Z.AI Coding Plan checked to allow the subscription plans. Fallback models are tried in order when the selected model fails; only allowed subscription entrypoints are eligible, and OpenRouter is never used as a fallback. A saved model or fallback whose entrypoint is disabled is dropped, and a chain with no allowed model stops before a scan or worker spends anything. When a policy file exists, saving a disabled entrypoint or an OpenRouter fallback is rejected. The policy is stored in `config/model-policy.json` under the data root; deleting that file restores the older all-entrypoint behaviour.

Subscription cost estimates use the published plans instead of a hand-entered token allowance. The Z.AI Coding Plan plan (Lite, Pro or Max) comes from its usage API when available, and each message is priced from the published input, cached-input and output credit multipliers, including off-peak pricing. OpenCode Go uses its published per-model token rates against the selected Go, Go Plus or Go Teams allowance. The plan selectors under **Entrypoint keys** keep a saved choice, and switching a plan is the only input needed.

In the private dashboard, **GitHub access** saves, replaces or removes the worker's GitHub token in `github.token` in that config directory. Only if the file is absent does the worker use `GITHUB_TOKEN` from its environment. The dashboard never sends a saved token back to the browser. Use the GitHub credential that submitted the report, so it can create the accepted advisory's temporary private fork, and give it write access to the advisory and fork if you intend to publish. You can also set `OPENROUTER_MODEL` and `OPENCODE_V1_BIN` in `.env`.

The admin dashboard also shows the current GitHub REST rate-limit windows. Authenticated users normally get 5,000 core requests per hour and 30 search requests per minute. The worker records `X-RateLimit-*` headers from every API response and refreshes all resource families from `GET /rate_limit`; if GitHub cannot be reached it falls back to those documented limits and its own request counts. Discovery pauses while fewer than 200 core requests remain and stops a run on a `403`/`429` that reports an exhausted limit. A separate disk column beside the API limits reports the data root filesystem's used and free space from the local filesystem, without an API request.

## Prepare and review a fix

While the scanner is running, `tokens-4-patches-patch-discover.timer` checks submitted advisories for active targets every two minutes. Once GitHub reports that the report was accepted, the worker starts the advisory's temporary private fork if it does not exist yet. GitHub creates the fork asynchronously, so the worker keeps checking for a few minutes, then starts the same patch job as the CLI and publishes a draft pull request in that fork. The worker token must be the reporter of the accepted report (or have permission to manage the advisory) for GitHub to allow the fork. The timer starts at most one job per run, the worker creates at most one fork per run, and targets that are no longer in the project pool are skipped. While an advisory is watched, the worker also adds itself under **Credits** on the advisory as the reporter, preserving any credits that are already there; the check is retried at most every six hours. Use `t4p patch-discover --dry-run` to see what it would start.

Run a job by hand when you want to override the saved model, retry a stopped proposal, or start work before the timer notices:

```sh
t4p remediate owner/repo GHSA-2345-6789-cfgh
t4p status owner/repo GHSA-2345-6789-cfgh
t4p remediate owner/repo GHSA-2345-6789-cfgh --publish
```

The worker checks that proposed edits apply to tracked files it inspected and checks Python and JSON syntax where applicable. Review and test the changes before merging. The status dashboard listens on loopback and only reads saved job status.

The agent also writes the draft-PR title and body and the maintainer reply itself. It may answer with an explanation only when feedback asks a question or does not warrant a code change, instead of inventing an edit just to publish something.

While a patch job exists, the deployed `tokens-4-patches-patch-watch.timer` checks the advisory thread and the draft PR about once a minute. It reads advisory comments plus pull-request issue comments, inline review comments and review summaries. When someone other than the worker's own account posts a new or edited comment and the thread has been quiet for two minutes, the worker resumes the same session with the human comment stack and rewrites the proposal. Comments are treated as untrusted data; the worker can only write `proposal.json`. For a published draft PR, a successful revision force-updates the patch branch only while it still points at the recorded commit, so it cannot overwrite someone else's work.

The worker posts short status updates on the advisory when work starts, a proposal or draft PR is ready, feedback is being applied, a revision finishes or fails, and the job stops. It acknowledges feedback immediately with a short “Working on it! :)” reply before the longer revision starts, then replies again when the patch is updated. GitHub allows reading pull-request conversation comments but rejects regular issue comments on temporary-fork pull requests (“workspace repositories”). Inline review comments get a threaded reply on the same line; other PR feedback gets a pull-request review summary, which appears in the PR conversation; if GitHub rejects that too, it falls back to the advisory thread. Delivery is recorded in `state/patch-messages.sqlite3` and each message carries an idempotency marker, so retries, restarts and GitHub's comment-list lag do not post the same update twice. A failed reply is retried with backoff without blocking the patch. When the draft PR is merged or closed, or the advisory is published or closed, the worker records that state and stops checking the job. The admin **Patch jobs** panel lists only jobs that are still being prepared or watched, so merged, closed and published advisories disappear from it. Run `t4p patch-watch --dry-run` to see which jobs would be revised.

## Development

Build the frontend bundles from `frontend/` with:

```sh
npm install
npm run build
```

Run the test suite without credentials or network access:

```sh
python3 -m unittest discover -s tests
```

See [Recovery](RECOVERY.md) for backups, data roots and restoring a deployment on a new host.

## Contributing

Pull requests are welcome. Keep changes scoped, add or update tests where practical, and run the test suite above before opening a PR.

## Security

Report vulnerabilities privately as described in [SECURITY.md](SECURITY.md). Do not open a public issue for a security bug in this project.

## License

MIT — see [LICENSE](LICENSE).
