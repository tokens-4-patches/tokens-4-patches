#!/usr/bin/env bash
set -euo pipefail
umask 077

force_runtime=0
with_service=1
build=1
tailnet=auto
follow_logs=0
for arg in "$@"; do
  case $arg in
    --with-runtime) force_runtime=1 ;;
    --no-service) with_service=0 ;;
    --prebuilt) build=0 ;;
    --no-tailscale) tailnet=off ;;
    --tailnet-required) tailnet=required ;;
    --follow-logs) follow_logs=1 ;;
    -h|--help)
      printf 'Usage: t4p deploy [--prebuilt] [--with-runtime] [--no-service | --follow-logs] [--no-tailscale | --tailnet-required]\n'
      exit 0
      ;;
    *) printf 'Unknown option: %s\n' "$arg" >&2; exit 2 ;;
  esac
done

root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
destination=$HOME/.local/share/tokens-4-patches
source_link=$destination/source-checkout
bin_dir=$HOME/.local/bin
unit_dir=${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user
units=(tokens-4-patches-{dashboard,review,public-status,scan}.service tokens-4-patches-patch-{watch,discover}.timer)
supporting_units=(tokens-4-patches-patch-{watch,discover}.service)

if (( EUID == 0 )); then
  printf 'Run this installer as the account that will operate t4p.\n' >&2
  exit 1
fi
if (( ! with_service )) && [[ $tailnet == required ]]; then
  printf '%s\n' '--tailnet-required needs running services; remove --no-service.' >&2
  exit 2
fi
if (( ! with_service && follow_logs )); then
  printf '%s\n' '--follow-logs needs running services; remove --no-service.' >&2
  exit 2
fi
if (( follow_logs )); then
  command -v journalctl >/dev/null || { printf 'journalctl is required for --follow-logs.\n' >&2; exit 1; }
fi
python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' || {
  printf 'Python 3.11 or later is required.\n' >&2
  exit 1
}
git --version >/dev/null
for file in "$root/t4p" "$root"/scripts/{serve_dashboard,serve_status,serve_review,service_ready,remediate,patch_feedback,patch_discovery,patch_messages,github_rate,github_sync,security_route,scan_order}.py \
            "$root"/scripts/{schedule_config,scan_config,review_submission,finding_discussion,providers,model_config,model_catalog,opencode_go_usage,provider_limit,snapshot_cache}.py \
            "$root"/scripts/{scan_lib,scan_target,scan_cycle,scan_loop}.sh \
            "$root"/scripts/{patch-agent,finding-agent}.md \
            "$root"/dashboard/{index.html,guide.html,dashboard.css,status.js} "$root"/web/{index.html,t4p.png} \
            "$root"/systemd/tokens-4-patches-patch-{watch,discover}.{service,timer}; do
  if [[ ! -f $file ]]; then
    printf 'Missing installer input: %s\n' "$file" >&2
    exit 1
  fi
done
if [[ -e $source_link && ! -L $source_link ]]; then
  printf 'Refusing to replace an existing path: %s\n' "$source_link" >&2
  exit 1
fi
if [[ -e $bin_dir/t4p || -L $bin_dir/t4p ]]; then
  if [[ ! -L $bin_dir/t4p || $(readlink -- "$bin_dir/t4p") != "$destination/t4p" ]]; then
    printf 'Refusing to overwrite an existing launcher: %s\n' "$bin_dir/t4p" >&2
    exit 1
  fi
fi
if (( with_service )); then
  command -v curl >/dev/null || { printf 'curl is required for dashboard checks.\n' >&2; exit 1; }
  systemctl --user show-environment >/dev/null || {
    printf 'A systemd user session is required; use --no-service to install without one.\n' >&2
    exit 1
  }
fi

install_runtime() (
  version=1.19.6
  case $(uname -m) in
    x86_64)
      asset=opencode-linux-x64-baseline.tar.gz
      digest=8443113b3f3dfebf8b0fa91c4377e5519a62b9231732d9344a5df001e4a852b3
      ;;
    aarch64)
      asset=opencode-linux-arm64.tar.gz
      digest=5b68c1f4c5e75b4134e664cc8f36d634d64208d4fcfe5bcf3b48bab699c2dbac
      ;;
    *) printf 'Automatic OpenCode install supports Linux x86-64 and ARM64.\n' >&2; exit 1 ;;
  esac
  install -d -m 700 -- "$destination/runtime"
  scratch=$(mktemp -d "$destination/runtime/.install.XXXXXXXX")
  trap 'rm -f -- "$scratch/$asset" "$scratch/opencode"; rmdir -- "$scratch"' EXIT
  url=https://github.com/anomalyco/opencode/releases/download/v$version/$asset
  curl --fail --silent --show-error --location --retry 2 --output "$scratch/$asset" "$url"
  printf '%s  %s\n' "$digest" "$scratch/$asset" | sha256sum --check
  tar -xOzf "$scratch/$asset" opencode > "$scratch/opencode"
  chmod 700 -- "$scratch/opencode"
  if [[ $("$scratch/opencode" --version) != "$version" ]]; then
    printf 'The downloaded runtime could not run as OpenCode %s on this host.\n' "$version" >&2
    exit 1
  fi
  mv -fT -- "$scratch/opencode" "$destination/runtime/opencode"
)

offer_tailscale_install() (
  if command -v tailscale >/dev/null || [[ ! -t 0 ]]; then
    return
  fi
  printf 'Install Tailscale on this host with the official tailscale.com Linux installer (uses sudo)? [y/N] ' >&2
  read -r answer || return 0
  case $answer in y|Y|yes|YES) ;; *) return 0 ;; esac
  installer=$(mktemp)
  trap 'rm -f -- "$installer"' EXIT
  curl --proto '=https' --proto-redir '=https' --fail --silent --show-error --location \
    --output "$installer" https://tailscale.com/install.sh
  sh "$installer"
)

install -d -m 700 -- "$destination"
printf 'Deploying from %s to %s\n' "$root" "$destination"
exec 9>"$destination/.deploy.lock"
flock -n 9 || { printf 'Another deployment is running for this account.\n' >&2; exit 1; }

if (( build )); then
  printf 'Building public and private dashboards from package-lock.json.\n'
  bash "$root/scripts/build_frontend.sh"
else
  printf 'Using the dashboard bundles already built in this checkout.\n'
fi
for asset in "$root"/web/{ui.js,ui.css} "$root"/review/{desk.js,desk.css}; do
  [[ -s $asset ]] || { printf 'Missing frontend build output: %s\n' "$asset" >&2; exit 1; }
done

runtime=''
if (( ! force_runtime )); then
  for binary in "$destination/runtime/opencode" /usr/local/bin/opencode1 "$HOME/.opencode-v1/bin/opencode"; do
    if [[ -x $binary ]] && [[ $("$binary" --version 2>/dev/null) == 1.19.6 ]]; then
      runtime=$binary
      break
    fi
    # The launcher prefers the bundled binary whenever present. Replace a bad
    # bundle instead of silently selecting a fallback it would never use.
    [[ $binary != "$destination/runtime/opencode" || ! -e $binary ]] || break
  done
fi
if [[ -z $runtime ]]; then
  printf 'Installing verified patch runtime (OpenCode 1.19.6).\n'
  install_runtime
  runtime=$destination/runtime/opencode
fi
printf 'Patch runtime: %s (1.19.6)\n' "$runtime"
# Running shells and systemd may open the launcher during a redeploy.
# Publish a complete copy with a rename instead of rewriting the live file.
new_launcher=$(mktemp "$destination/.t4p.XXXXXXXX")
journal_args=()
cleanup() {
  local rc=$?
  rm -f -- "$new_launcher"
  if (( rc != 0 && ${#journal_args[@]} )); then
    printf 'Service logs from this deployment:\n' >&2
    journalctl "${journal_args[@]}" >&2 || true
  fi
}
trap cleanup EXIT
install -m 700 -- "$root/t4p" "$new_launcher"
mv -fT -- "$new_launcher" "$destination/t4p"
for folder in scripts dashboard review web; do
  install -d -m 700 -- "$destination/$folder"
  for file in "$root/$folder"/*; do
    case $file in
      # The scanner loop executes the runner scripts directly, so they keep
      # their executable bit. Everything else is run through an interpreter.
      *.sh) install -m 700 -- "$file" "$destination/$folder/" ;;
      *.py|*/patch-agent.md|*/finding-agent.md|*.html|*.css|*.js|*.png) install -m 600 -- "$file" "$destination/$folder/" ;;
    esac
  done
done
mkdir -p -- "$bin_dir"
if [[ ! -L $bin_dir/t4p ]]; then
  ln -s -- "$destination/t4p" "$bin_dir/t4p"
fi

if (( with_service )); then
  printf 'Installing and restarting user services.\n'
  if (( follow_logs )); then
    journal_args=(--user --no-pager --output=short-iso-precise --since="@$(date +%s)" --lines=all)
    for unit in "${units[@]}" "${supporting_units[@]}"; do
      journal_args+=(--unit="$unit")
    done
  fi
  mkdir -p -- "$unit_dir"
  for unit in "${units[@]}" "${supporting_units[@]}"; do
    install -m 644 -- "$root/systemd/$unit" "$unit_dir/$unit"
  done
  systemctl --user daemon-reload
  systemctl --user enable "${units[@]}"
  if command -v loginctl >/dev/null && [[ $(loginctl show-user "$(id -u)" -p Linger --value 2>/dev/null) == no ]]; then
    if ! loginctl --no-ask-password enable-linger "$(id -un)"; then
      printf 'Services may stop after logout. For unattended boot, enable lingering for %s.\n' "$(id -un)" >&2
    fi
  fi
  systemctl --user restart "${units[@]}"
  for unit in "${units[@]}"; do
    if ! systemctl --user is-active --quiet "$unit"; then
      printf 'Deployment failed: check systemctl --user status %s\n' "$unit" >&2
      exit 1
    fi
    if [[ $unit == *.timer ]]; then
      printf '%s: timer active\n' "$unit"
      continue
    fi
    if [[ $unit == tokens-4-patches-scan.service ]]; then
      # The scanner has no listener. It is ready once its loop holds the scheduler lock.
      state=$(systemctl --user show "$unit" --property=Environment --value | tr ' ' '\n' | tr -d '"' | sed -n 's/^T4P_DATA_ROOT=//p')
      state=${state:-${XDG_STATE_HOME:-$HOME/.local/state}/tokens-4-patches}/state
      ready=0
      for _ in {1..50}; do
        if python3 -c 'import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); from collect_status import runner_lock_held; sys.exit(0 if runner_lock_held(Path(sys.argv[2]), "loop.lock") is True else 1)' "$root/scripts" "$state" 2>/dev/null; then
          ready=1
          break
        fi
        sleep 0.2
      done
      if (( ! ready )); then
        printf 'Deployment failed: the scanner did not start; check systemctl --user status %s\n' "$unit" >&2
        exit 1
      fi
      printf '%s: scanner service active\n' "$unit"
      continue
    fi
    status=$(systemctl --user show "$unit" --property=StatusText --value)
    url=${status#Listening on }
    if [[ $url != http://* ]] || ! curl --noproxy '*' --max-time 10 --fail --silent --show-error --output /dev/null -- "$url"; then
      printf 'HTTP check failed for %s (%s).\n' "$unit" "$status" >&2
      exit 1
    fi
    printf '%s: HTTP OK at %s\n' "$unit" "$url"
    if [[ $unit == tokens-4-patches-public-status.service ]]; then
      public_url=$url
    fi
  done
  if [[ $tailnet == off ]]; then
    printf 'Tailscale skipped (--no-tailscale).\n'
  elif [[ $public_url != http://127.0.0.1:8767/ ]]; then
    printf 'Tailscale skipped: public status uses a custom address (%s).\n' "$public_url" >&2
    [[ $tailnet != required ]] || exit 1
  else
    offer_tailscale_install
    tailnet_args=()
    [[ $tailnet != required ]] || tailnet_args+=(--tailnet-required)
    python3 "$root/bootstrap/dashboard_tailnet.py" "${tailnet_args[@]}"
  fi
else
  printf 'Services and Tailscale skipped (--no-service).\n'
fi
ln -sfnT -- "$root" "$source_link"
printf 'Deployment complete. Launcher: %s/t4p\n' "$bin_dir"
if (( follow_logs )); then
  printf 'Following t4p service logs. Press Ctrl+C to stop following.\n'
  exec 9>&-
  exec journalctl "${journal_args[@]}" --follow
fi
