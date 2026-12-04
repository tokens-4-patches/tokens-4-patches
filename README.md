# tokens-4-patches

Self-hosted dashboards and tools for reviewing security findings and preparing patches. `t4p` deploys the web views, reads saved findings and project status, and prepares fixes for accepted GitHub security advisories. A fix is based on a pinned commit and can be published as a draft PR in the advisory's temporary private fork.

## Install on a fresh host

Use a Linux account with Bash, Git, and Python 3.11 or later. Run from the checkout:

```sh
bash bootstrap/install.sh --with-runtime
export PATH="$HOME/.local/bin:$PATH"
```

`--with-runtime` needs `curl`, `tar`, and `sha256sum`. It downloads and verifies OpenCode 1.19.6 for Linux x86-64 or ARM64. If you already have a compatible OpenCode 1.x binary, omit `--with-runtime` and set `OPENCODE_V1_BIN` to its absolute path if needed. The installer enables three systemd user services. On a host without a systemd user session, add `--no-service` and run the commands below yourself.

After updating the checkout, run `t4p deploy` from any directory. The launcher remembers the last checkout you deployed. To switch checkouts, or reconnect one after moving it, run `./t4p deploy` from its root.

To have the dashboards start at boot without logging in, enable lingering for the service account with `loginctl enable-linger "$USER"`.

## Dashboards

| View | Run manually | Address used by the service |
| --- | --- | --- |
| Public project status: project pool, active runs, and estimated spend | `t4p public-status --port 8767` | `http://127.0.0.1:8767/` |
| Local findings review | `t4p review` | `http://127.0.0.1:8766/` |
| Private patch status and operator guide | `t4p dashboard --brand 'Security Desk'` | `http://127.0.0.1:8765/` |

For a remote host, for example, run `ssh -N -L 8765:127.0.0.1:8765 user@host` and open `http://127.0.0.1:8765/`. The status and review commands can read an existing deployment's data in place by setting `T4P_DATA_ROOT` to its root directory. A new installation has no projects, findings, or saved jobs. The read-only views display recorded activity; this distribution does not include the legacy scan scheduler or automated exploit pipeline.

The deployed public status page is included in `web/` and can be served without Node. Its React source is in `frontend/`. To change the public view, run `npm ci --include=dev` and `npm run build:status` from the checkout, then `t4p deploy`. The findings review page summarizes review decisions and submissions from the SQLite database; it does not display private finding text.

## Configure credentials

Supply `GITHUB_TOKEN` and `OPENROUTER_API_KEY` in your shell, or put them in `${XDG_CONFIG_HOME:-$HOME/.config}/tokens-4-patches/.env` using Bash assignments. Create the file with mode `0600`. You can also set `OPENROUTER_MODEL` and `OPENCODE_V1_BIN` there. The `t4p remediate` wrapper reads this file; the dashboard and status command do not. Use a GitHub credential with access to the advisory and its temporary private fork, including write access if you intend to publish. The installer copies source and a user-service unit; credentials, state, and the downloaded executable live outside the checkout.

## Prepare and review a fix

Once the maintainer accepts the report and creates a temporary private fork:

```sh
t4p remediate owner/repo GHSA-2345-6789-cfgh
t4p status owner/repo GHSA-2345-6789-cfgh
t4p remediate owner/repo GHSA-2345-6789-cfgh --publish
```

The worker checks that the proposed edits apply to tracked files it inspected and checks Python and JSON syntax where applicable. Review and test the proposed changes before merging. The dashboard listens on loopback and can be reached over an SSH tunnel when deployed on another machine. It only reads saved job status.

See [Recovery](RECOVERY.md) for backups and fresh-host verification. Run `python3 -m unittest discover -s tests` to test the checkout without credentials or network access.
