# Recovering tokens-4-patches

1. Clone this repository into a new checkout and run `python3 -m unittest discover -s tests`.
2. Run `./t4p deploy` as the account that will operate it. This rebuilds the frontend, ensures the pinned patch runtime is available, starts the services, and checks Tailscale access. For a recovery check without systemd, add `--no-service`.
3. Restore the GitHub token and the provider keys you use (`OPENROUTER_API_KEY`, and `ZAI_API_KEY` for the Z.AI Coding Plan) from your password manager. For a file-based setup, put them in `${XDG_CONFIG_HOME:-$HOME/.config}/tokens-4-patches/.env` with mode `0600`. The worker's GitHub token and its saved patch models (`github.token` and `patch-models/` in that same directory) are restored the same way.
4. To resume jobs, restore the complete `${XDG_STATE_HOME:-$HOME/.local/state}/tokens-4-patches` directory with ownership restricted to the operator. Stop active jobs before taking a backup, or capture a consistent filesystem snapshot. This directory contains private advisory content, source snapshots, proposals, and OpenCode sessions. Store the backup encrypted and outside Git. A fresh install can start new jobs without it.
5. Run `~/.local/bin/t4p status owner/repo GHSA-2345-6789-cfgh` for a known job. A clean instance returns `not_started`. Check the dashboard with `systemctl --user status tokens-4-patches-dashboard.service`, or start it with `~/.local/bin/t4p dashboard` if you installed without the service.

Use `T4P_STATE_DIR` to point the wrapper at an existing compatible patch job directory. An existing checkout's `scripts/remediate.py` state can be restored this way. For the other views, `T4P_DATA_ROOT` selects the root of a restored deployment:

| Relative path beneath `T4P_DATA_ROOT` | Purpose |
| --- | --- |
| `config/repos.txt`, `config/target-visibility.json`, `config/schedule.json`, `config/scan-overrides.json`, `config/model.txt` | Project pool and its public visibility rules, the scanner schedule, the default scan model and per-target phase settings. Restore together before exposing the status view or enabling the scanner. `state/model-catalog.json` is only a cache of provider model lists and is rebuilt by the scanner. |
| `state/findings.sqlite3` | Saved findings for local review. |
| `state/opencode-v1/data/opencode/opencode.db` | Recorded OpenCode spend. |
| `runs/`, `state/` | Per-project metadata, activity, and scheduler records read by the status page. Active processes and locks are not recoverable records. |

For SQLite, use its backup API or stop the writer and take a consistent filesystem snapshot, including any journal files. Treat all of these paths as private data: they belong in an encrypted off-machine backup, not a Git remote. A source clone alone can restore the dashboards and worker, but it cannot restore private history. On a replacement host, set `T4P_DATA_ROOT` in a `[Service]` drop-in for `tokens-4-patches-public-status.service`, `tokens-4-patches-review.service` and `tokens-4-patches-scan.service`; restart those user services after `systemctl --user daemon-reload`.
