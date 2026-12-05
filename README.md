# tokens-4-patches

Self-hosted dashboards and tools for scanning your own repositories for vulnerabilities, reviewing the findings and preparing patches. `t4p` deploys the web views and the scanner, reads saved findings and project status, and prepares fixes for accepted GitHub security advisories. A fix is based on a pinned commit and can be published as a draft PR in the advisory's temporary private fork.

## Install on a fresh host

On a Linux host with Bash, Git, Python 3.11+, `curl`, `tar`, `sha256sum`, `flock`, and a systemd user session, run this from the checkout as the account that will operate the services:

```sh
./t4p deploy
```

Deploy builds the public dashboard from the locked frontend dependencies, reuses OpenCode 1.19.6 or downloads and verifies it on Linux x86-64 or ARM64, installs the app, and enables and restarts its four user services. The scanner service starts paused. It checks each dashboard over HTTP before checking Tailscale. Where permitted, it enables lingering so the services start at boot without an SSH login. The first build or runtime download requires internet access.

After updating the checkout, run `t4p deploy` from any directory (`~/.local/bin` must be on `PATH`). The launcher remembers the last checkout you deployed. To switch checkouts, or reconnect one after moving it, run `./t4p deploy` from its root.

Tailscale access is for the public status view only. In an interactive terminal, deploy offers to install Tailscale from its official Linux installer and start browser login if needed. If the hostname's default HTTPS route already points to the public status service, deploy prints that URL. Otherwise it keeps or creates a tailnet-only route on port `8444`. It preserves existing routes and does not enable public Funnel access. If Tailscale is unavailable or needs administrator approval, the local dashboards still work.

| Deploy option | When to use it |
| --- | --- |
| `--tailnet-required` | Fail the deployment if the tailnet route cannot be verified. |
| `--no-tailscale` | Leave network configuration alone. |
| `--prebuilt` | Use the checked-in public dashboard bundle without rebuilding. |
| `--no-service` | Install the files without starting services or configuring Tailscale. |
| `--follow-logs` | Show this deployment's systemd user-service logs and keep following them after deploy. Press Ctrl+C to stop following. |
| `--with-runtime` | Force a fresh verified installation of the pinned OpenCode runtime. |

Use `t4p deploy --follow-logs` on the server, then try the dashboard action in a browser. Look for `admin.request` entries with the API route, HTTP status, duration and request ID. The ID also appears in the browser's Network panel as the `X-Request-ID` response header. Request bodies, credentials and query strings are excluded. If deployment fails while configuring or checking the services, it prints the available journal entries and exits.

## Dashboards

| View | Run manually | Address used by the service |
| --- | --- | --- |
| Public project status: project pool, running work, scan order, and estimated spend | `t4p public-status --port 8767` | `http://127.0.0.1:8767/` |
| Private admin dashboard and findings list | `t4p review` | `http://127.0.0.1:8766/` |
| Private patch status and operator guide | `t4p dashboard --brand 'Security Desk'` | `http://127.0.0.1:8765/` |
| Continuous scanner over the project pool | `t4p scan` | No listener; `tokens-4-patches-scan.service` |

For a remote host, for example, run `ssh -N -L 8765:127.0.0.1:8765 user@host` and open `http://127.0.0.1:8765/`. The status and review commands can read an existing deployment's data in place by setting `T4P_DATA_ROOT` to its root directory. A new installation has no projects, findings, or saved jobs.

The deployed public status page is included in `web/` and can be served without Node. To change the web interfaces, edit `frontend/` and run `t4p deploy`. The private dashboard can add, remove, restore and permanently delete targets, start a scan of one target, change public visibility, and show recorded spend and activity. **Model providers**, **Scanner stages**, **Patch settings** and **GitHub access** are folded under **Settings**. New targets start private; the **Public listing** switch lists a target on the public status page. Removing a target preserves its records and settings; **Delete permanently**, offered only on a removed target, erases its saved findings, review and submission records, scan workspace, clone, overrides, visibility, patch model override, submission previews and saved patch jobs from this host and cannot be undone. **Run now** queues one target for the scanner service, which starts it on its next poll even while automatic cycles are paused; a cycle already running finishes first. It uses the saved phases and models for that target and does not run the submission step. Under **Patch settings**, set the default patch model; use **Overrides** on a project to choose a different one. A model is `provider/model`, such as `openrouter/author/model` or `zai-coding-plan/glm-5.4`. Each model field selects a provider and then searches that provider's models as you type; a model ID can also be typed. `t4p remediate` chooses `--model`, then the project override, then the dashboard default, then `OPENROUTER_MODEL`, then the built-in model. Adding a target does not start a scan. **Model providers** shows which provider keys the scanner service has found. The scanner service refreshes each provider's model list about once a day into `state/model-catalog.json`; the dashboard reads only that list, and no key reaches the browser.

The **Activity** column in the private dashboard names the current scan phase for a running target, and **Run details** in the row menu shows the stage history for its latest run. If a restart interrupts a run, **Resume from phase N** in **Run details**, or **Resume interrupted run** in the row menu, continues that target from the interrupted phase using its saved selection. The scanner also queues interruptions since the last completed cycle automatically when it starts with automatic scanning enabled; older ones stay available through the resume action. A manual run or a resumed run finishes after the scan phases; the next automatic cycle performs the submission step. Stage details are available only after the admin token is accepted; the public status page continues to list running public projects without them.

**Estimated total spend** is a button on both dashboards. It opens a full-screen usage graph with one line per model, switchable between tokens and estimated cost. OpenRouter rows use the cost recorded by OpenCode. Z.AI Coding Plan rows record no cost, so their usage is estimated from token counts at rough API list prices. The graph endpoint exposes only model IDs, timestamps, token counts and estimated costs; project names, workspaces, sessions and messages stay private.

`/findings.html` indexes saved workspace findings and joins them to review, submission and patch records. Operators can search, expand records, mark open findings irrelevant or restore them. For a confirmed, verified finding in the pool, preview the exact private report or draft advisory before sending it to GitHub. An uncertain send requires manual reconciliation before retrying. `/summary` retains the aggregate counts.

To set your own admin login token, add `ADMIN_TOKEN='your chosen token'` to `${XDG_CONFIG_HOME:-$HOME/.config}/tokens-4-patches/.env` (mode `0600`), then run `systemctl --user restart tokens-4-patches-review.service`. A nonempty `ADMIN_TOKEN` already in the service environment takes precedence. With neither setting, the generated `admin.token` in the same directory remains in use. For a tailnet-only proxy, route a separate HTTPS port to `127.0.0.1:8766` and set `T4P_REVIEW_HOST` to the exact external `hostname:port` in the review service's environment. Keep this route separate from the public Funnel. The private dashboard remembers an accepted token in this browser's local storage so a new tab on the same origin does not ask again; **Lock** removes it.

**Scanner stages** edits the saved configuration in `config/schedule.json` and `config/scan-overrides.json`. Phases 1–6 can be selected globally and, under each target's **Overrides**, per target, and each phase can use its own model. The same cards hold the scanner's pause and enable control. **Default scan model** at the end of the panel is saved in `config/model.txt` and is used by every phase that does not save a model of its own. An older `config/openrouter.model` file is read until the default scan model is first saved. See [Scan your own repositories](#scan-your-own-repositories) for what runs and what it spends.

## Scan your own repositories

The scanner runs [CodeCome](https://github.com/pruiz/CodeCome) on each target in `config/repos.txt`. It builds a Docker sandbox for the repository, then runs the phases you select. Phase 1 profiles the repository and its sandbox, 2 proposes vulnerabilities, 3 challenges them, 4 validates each one inside the sandbox, 5 develops a proof of concept that shows the impact, and 6 writes a local report under `runs/<target>/itemdb/`. Scan only software you own or whose maintainers asked you to test it.

| To do this | Run |
| --- | --- |
| Scan one target now | `t4p run owner/repo "1 2 3"` |
| Build a workspace without running an agent | `t4p run owner/repo --prepare-only` |
| Scan every target once | `t4p cycle "1 2 3"` |
| Run the scheduler in the foreground | `t4p scan` |

`t4p run` uses the saved global phase selection when no phases are given. A target's own selection applies to automatic cycles and to `t4p cycle`; phases given on the command line are kept as given. A phase uses the target's model, then the global phase model, then the default model. Before a phase starts, the scanner checks that the key of that model's provider is set.

The scheduler is the `tokens-4-patches-scan.service` user service. It reads `config/schedule.json` every ten seconds and starts paused, so no cycle runs until you choose **Enable scanner** under **Scanner stages**. An enabled scheduler starts a cycle once the interval has elapsed since the last one, so enabling it can start one immediately. Each cycle runs every target in the pool and then takes the submission step. **Pause scanner** stops new cycles; a cycle already running finishes. Phases 4–6 cost the most, so start with phases 1–3 or a long interval to measure the cost for your targets.

The scanner needs Docker, `git`, `rsync`, `make` and `python3-venv` on the host, with the operator in the `docker` group. The first run for each workspace creates a Python environment and installs CodeQL. CodeCome is cloned into the data root on first use and follows its upstream default branch. If a cycle cannot start because a tool, Docker or the key of the first phase's model provider is unavailable, it spends nothing and is retried after ten minutes.

Group membership reaches only sessions that start after it was granted. If the scanner service cannot reach Docker, **Scanner stages** says so. On the host, run `sudo bash bootstrap/docker_access.sh`; it gives the operator access to the Docker socket without restarting the user session.

## Submit findings

Nothing reaches GitHub until it is sent. The submission step saves a preview for each eligible finding under `state/advisories/`, and the **Findings** page previews and sends a private report or a draft advisory for one finding at a time. Only a finding with a confirmed validation and saved evidence is eligible, and each finding is sent once. Turning off **Preview only (dry run)** on stage 7 lets the submission step send up to the saved number of reports per cycle without individual review. A rejected report is not retried for six hours, and an uncertain outcome waits to be reconciled on the **Findings** page.

If GitHub rejects a report because private vulnerability reporting is disabled, the finding is marked **Blocked** instead of being retried every cycle. The worker checks `.github/SECURITY.md`, `SECURITY.md` and `docs/SECURITY.md` in the repository and its owner's `.github` repository. When a security policy exists, the finding shows the policy link and no public issue is opened. Otherwise, if issues are enabled, the worker opens one public, detail-free issue asking an admin to enable private vulnerability reporting and linking GitHub's setup guide. If issues are also disabled, or only discussions are available, it records that there is no usable reporting channel. Preview the finding again after a channel is enabled; automatic submission does not retry blocked findings.

## Configure credentials

Set a key for each provider whose models you use: `OPENROUTER_API_KEY` for OpenRouter and `ZAI_API_KEY` for the Z.AI Coding Plan. Put them in your shell or in `${XDG_CONFIG_HOME:-$HOME/.config}/tokens-4-patches/.env` using Bash assignments (mode `0600`); the scanner service reads the file when it starts, so restart it after a change. Each phase checks that the key of its model's provider is set, a patch job passes its model's provider only that key, and **Model providers** in the dashboard reports which keys the scanner service has found without sending a key to the browser. In the private admin dashboard, **GitHub access** lets you save, replace or remove the worker's GitHub token. The worker reads `github.token` from that same config directory; only if the file is absent does it use `GITHUB_TOKEN` from its environment. The dashboard never sends a saved token back to the browser. Use a GitHub credential with access to the advisory and its temporary private fork, including write access if you intend to publish. You can also set `OPENROUTER_MODEL` and `OPENCODE_V1_BIN` in `.env`. The `t4p remediate` wrapper reads this file; `t4p review` imports only `ADMIN_TOKEN` from it.

## Prepare and review a fix

Once the maintainer accepts the report and creates a temporary private fork:

```sh
t4p remediate owner/repo GHSA-2345-6789-cfgh
t4p status owner/repo GHSA-2345-6789-cfgh
t4p remediate owner/repo GHSA-2345-6789-cfgh --publish
```

The worker checks that the proposed edits apply to tracked files it inspected and checks Python and JSON syntax where applicable. Review and test the proposed changes before merging. The dashboard listens on loopback and can be reached over an SSH tunnel when deployed on another machine. It only reads saved job status.

While a patch job exists, the deployed `tokens-4-patches-patch-watch.timer` checks the advisory thread about once a minute. When someone other than the worker's own GitHub account posts a new or edited comment, and the thread has been quiet for two minutes, the worker resumes the same patch session with the whole human comment stack and rewrites the proposal. Existing non-worker comments count as feedback on the first check. Comments are treated as untrusted data; the worker can only write `proposal.json`. A failed revision restores the previous proposal and records **Feedback not applied**. For a published draft PR, a successful revision force-updates the patch branch only while it still points at the commit the worker recorded, so it cannot overwrite someone else's work; the PR link stays the same.

After a successful revision the worker posts a short maintainer-facing reply on the advisory thread. The patch agent writes the summary in the optional `reply` field of `proposal.json`; if it omits one, the worker uses a default that names the changed files. The reply includes the draft PR link and a hidden revision marker so a retry cannot post it twice. A failed reply is retried up to three times without blocking the patch. When the draft PR is merged or closed, or the advisory is published or closed, the worker records **Patch merged**, **Patch closed** or **Advisory closed** and stops checking that job. If the advisory comments API is unavailable, the job is left unchanged and retried on a later tick. Run `t4p patch-watch --dry-run` to see which jobs would be revised.

The watcher can also adopt patch jobs from the previous SQLite-backed state on its first run: set `T4P_DATA_ROOT` to that deployment's data root (the same value the scanner and review services use) and run `t4p patch-watch` once. Jobs without a matching saved agent workspace are skipped.

See [Recovery](RECOVERY.md) for backups and fresh-host verification. Run `python3 -m unittest discover -s tests` to test the checkout without credentials or network access.
