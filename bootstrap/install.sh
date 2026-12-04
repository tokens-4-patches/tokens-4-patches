#!/usr/bin/env bash
set -euo pipefail
umask 077

with_runtime=0
with_service=1
for arg in "$@"; do
  case $arg in
    --with-runtime) with_runtime=1 ;;
    --no-service) with_service=0 ;;
    -h|--help)
      printf 'Usage: bash bootstrap/install.sh [--with-runtime] [--no-service]\n'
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
units=(tokens-4-patches-{dashboard,review,public-status}.service)

if (( EUID == 0 )); then
  printf 'Run this installer as the account that will operate t4p.\n' >&2
  exit 1
fi
python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' || {
  printf 'Python 3.11 or later is required.\n' >&2
  exit 1
}
git --version >/dev/null
for file in "$root/t4p" "$root"/scripts/{serve_dashboard,serve_status,serve_review,remediate}.py \
            "$root"/dashboard/{index.html,guide.html,dashboard.css,status.js} "$root"/web/{ui.html,ui.js,ui.css}; do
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
  printf '%s  %s\n' "$digest" "$scratch/$asset" | sha256sum --check --status
  tar -xOzf "$scratch/$asset" opencode > "$scratch/opencode"
  chmod 700 -- "$scratch/opencode"
  mv -fT -- "$scratch/opencode" "$destination/runtime/opencode"
)

if (( with_runtime )); then
  install_runtime
fi
install -d -m 700 -- "$destination"
printf 'Deploying from %s to %s\n' "$root" "$destination"
# Running shells and systemd may open the launcher during a redeploy.
# Publish a complete copy with a rename instead of rewriting the live file.
new_launcher=$(mktemp "$destination/.t4p.XXXXXXXX")
trap 'rm -f -- "$new_launcher"' EXIT
install -m 700 -- "$root/t4p" "$new_launcher"
mv -fT -- "$new_launcher" "$destination/t4p"
for folder in scripts dashboard review web; do
  install -d -m 700 -- "$destination/$folder"
  for file in "$root/$folder"/*; do
    case $file in
      *.py|*/patch-agent.md|*.html|*.css|*.js) install -m 600 -- "$file" "$destination/$folder/" ;;
    esac
  done
done
mkdir -p -- "$bin_dir"
if [[ ! -L $bin_dir/t4p ]]; then
  ln -s -- "$destination/t4p" "$bin_dir/t4p"
fi

if (( with_service )); then
  mkdir -p -- "$unit_dir"
  for unit in "${units[@]}"; do
    install -m 644 -- "$root/systemd/$unit" "$unit_dir/$unit"
  done
  systemctl --user daemon-reload
  systemctl --user enable "${units[@]}"
  systemctl --user restart "${units[@]}"
  for unit in "${units[@]}"; do
    if ! systemctl --user is-active --quiet "$unit"; then
      printf 'Deployment failed: check systemctl --user status %s\n' "$unit" >&2
      exit 1
    fi
    printf '%s: %s\n' "$unit" "$(systemctl --user show "$unit" --property=StatusText --value)"
  done
else
  printf 'Services skipped (--no-service).\n'
fi
ln -sfnT -- "$root" "$source_link"
printf 'Deployment complete. Launcher: %s/t4p\n' "$bin_dir"
