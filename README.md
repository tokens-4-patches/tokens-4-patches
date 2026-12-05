# tokens-4-patches

Self-hosted dashboards and tools for reviewing security findings and preparing patches. `t4p` deploys the web views, reads saved findings and project status, and prepares fixes for accepted GitHub security advisories. A fix is based on a pinned commit and can be published as a draft PR in the advisory's temporary private fork.

## Install on a fresh host

On a Linux host with Bash, Git, Python 3.11+, `curl`, `tar`, `sha256sum`, `flock`, and a systemd user session, run this from the checkout as the account that will operate the services:

```sh
./t4p deploy
```

Deploy builds the public dashboard from the locked frontend dependencies, reuses OpenCode 1.19.6 or downloads and verifies it on Linux x86-64 or ARM64, installs the app, and enables and restarts its three user services. It checks each dashboard over HTTP before checking Tailscale. Where permitted, it enables lingering so the services start at boot without an SSH login. The first build or runtime download requires internet access.

After updating the checkout, run `t4p deploy` from any directory (`~/.local/bin` must be on `PATH`). The launcher remembers the last checkout you deployed. To switch checkouts, or reconnect one after moving it, run `./t4p deploy` from its root.

Tailscale access is for the public status view only. In an interactive terminal, deploy offers to install Tailscale from its official Linux installer and start browser login if needed. If the hostname's default HTTPS route already points to the public status service, deploy prints that URL. Otherwise it keeps or creates a tailnet-only route on port `8444`. It preserves existing routes and does not enable public Funnel access. If Tailscale is unavailable or needs administrator approval, the local dashboards still work.

| Deploy option | When to use it |
| --- | --- |
| `--tailnet-required` | Fail the deployment if the tailnet route cannot be verified. |
| `--no-tailscale` | Leave network configuration alone. |
| `--prebuilt` | Use the checked-in public dashboard bundle without rebuilding. |
| `--no-service` | Install the files without starting services or configuring Tailscale. |
| `--with-runtime` | Force a fresh verified installation of the pinned OpenCode runtime. |

## Dashboards

| View | Run manually | Address used by the service |
| --- | --- | --- |
| Public project status: project pool, active runs, and estimated spend | `t4p public-status --port 8767` | `http://127.0.0.1:8767/` |
| Private admin dashboard and findings list | `t4p review` | `http://127.0.0.1:8766/` |
| Private patch status and operator guide | `t4p dashboard --brand 'Security Desk'` | `http://127.0.0.1:8765/` |

For a remote host, for example, run `ssh -N -L 8765:127.0.0.1:8765 user@host` and open `http://127.0.0.1:8765/`. The status and review commands can read an existing deployment's data in place by setting `T4P_DATA_ROOT` to its root directory. A new installation has no projects, findings, or saved jobs. The read-only views display recorded activity; this distribution does not include the legacy scan scheduler or automated exploit pipeline.

The deployed public status page is included in `web/` and can be served without Node. To change the web interfaces, edit `frontend/` and run `t4p deploy`. The private dashboard can add, remove and restore targets, change public visibility, and show recorded spend and activity. New targets start private. Removing a target preserves its records and settings. Under **Patch settings**, set the default patch model; use **Overrides** on a project to choose a different one. `t4p remediate` chooses `--model`, then the project override, then the dashboard default, then `OPENROUTER_MODEL`, then the built-in model. Adding a target does not start a scan.

`/findings.html` indexes saved workspace findings and joins them to review, submission and patch records. Operators can search, expand records, mark open findings irrelevant or restore them. For a confirmed, verified finding in the pool, preview the exact private report or draft advisory before sending it to GitHub. An uncertain send requires manual reconciliation before retrying. `/summary` retains the aggregate counts.

To set your own admin login token, add `ADMIN_TOKEN='your chosen token'` to `${XDG_CONFIG_HOME:-$HOME/.config}/tokens-4-patches/.env` (mode `0600`), then run `systemctl --user restart tokens-4-patches-review.service`. A nonempty `ADMIN_TOKEN` already in the service environment takes precedence. With neither setting, the generated `admin.token` in the same directory remains in use. For a tailnet-only proxy, route a separate HTTPS port to `127.0.0.1:8766` and set `T4P_REVIEW_HOST` to the exact external `hostname:port` in the review service's environment. Keep this route separate from the public Funnel.

**Scanner stages** shows the saved seven-phase profile from `config/schedule.json`, `config/scan-overrides.json`, and `config/openrouter.model`. The same cards appear under each target's **Overrides**. Phases 1–5 display the saved selection and effective model. For phase 6 you can change local reporting and its model. Phase 7 has global submission type, dry-run and cycle limit settings, plus a per-target inclusion choice. Saving a setting does not start a scanner, send an advisory or change the patch worker's model. When the scheduler is offline these settings are saved for reference; manual per-finding submission remains separate.

## Configure credentials

Set `OPENROUTER_API_KEY` in your shell or in `${XDG_CONFIG_HOME:-$HOME/.config}/tokens-4-patches/.env` using Bash assignments (mode `0600`). In the private admin dashboard, **GitHub access** lets you save, replace or remove the worker's GitHub token. The worker reads `github.token` from that same config directory; only if the file is absent does it use `GITHUB_TOKEN` from its environment. The dashboard never sends a saved token back to the browser. Use a GitHub credential with access to the advisory and its temporary private fork, including write access if you intend to publish. You can also set `OPENROUTER_MODEL` and `OPENCODE_V1_BIN` in `.env`. The `t4p remediate` wrapper reads this file; `t4p review` imports only `ADMIN_TOKEN` from it.

## Prepare and review a fix

Once the maintainer accepts the report and creates a temporary private fork:

```sh
t4p remediate owner/repo GHSA-2345-6789-cfgh
t4p status owner/repo GHSA-2345-6789-cfgh
t4p remediate owner/repo GHSA-2345-6789-cfgh --publish
```

The worker checks that the proposed edits apply to tracked files it inspected and checks Python and JSON syntax where applicable. Review and test the proposed changes before merging. The dashboard listens on loopback and can be reached over an SSH tunnel when deployed on another machine. It only reads saved job status.

See [Recovery](RECOVERY.md) for backups and fresh-host verification. Run `python3 -m unittest discover -s tests` to test the checkout without credentials or network access.
