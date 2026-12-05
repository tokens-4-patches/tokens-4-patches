#!/usr/bin/env bash
# Run with sudo on the host when the scanner cannot reach Docker:
#
#   sudo bash bootstrap/docker_access.sh
#
# The scanner sandbox needs the Docker socket. Membership in the docker group
# only reaches processes that start after it was granted, so services whose
# session predates it cannot open the socket. Until that session restarts,
# this gives the operator a direct entry on the socket. It grants nothing
# beyond what the docker group already allows, and a reboot makes it
# unnecessary. If the Docker daemon restarts before then, run it again.
#
# It also retires the root-installed units of the legacy scanner, which the
# per-user services replace. Those unit files are moved, not deleted.
set -euo pipefail

if (( EUID != 0 )); then printf 'Run with sudo on the host.\n' >&2; exit 1; fi
operator=${SUDO_USER:-}
if [[ -z $operator || $operator == root ]]; then
  printf 'Run with sudo as the operator account, not as root.\n' >&2
  exit 1
fi
socket=/var/run/docker.sock

if ! id -nG "$operator" | tr ' ' '\n' | grep -qx docker; then
  printf '%s is not in the docker group. Run: usermod -aG docker %s\n' "$operator" "$operator" >&2
  exit 1
fi
if [[ ! -S $socket ]]; then
  printf 'Docker socket %s is missing. Is the Docker daemon running?\n' "$socket" >&2
  exit 1
fi
if ! command -v setfacl >/dev/null; then
  if command -v apt-get >/dev/null; then
    printf 'Installing the acl package for setfacl.\n'
    apt-get install -y --no-install-recommends acl
  else
    printf 'setfacl is required: install the acl package and run this again.\n' >&2
    exit 1
  fi
fi
setfacl -m "u:${operator}:rw" "$socket"
getfacl -p "$socket" 2>/dev/null | grep "^user:${operator}:" || true
printf 'Docker socket %s is now reachable for %s.\n' "$socket" "$operator"

archive=/var/backups/tokens4patches-legacy-units
legacy=(/etc/systemd/system/tokens4patches-*.service /etc/systemd/system/tokens4patches-*.service.d)
found=()
for path in "${legacy[@]}"; do
  [[ -e $path ]] && found+=("$path")
done
if (( ${#found[@]} )); then
  install -d -m 700 -- "$archive"
  for path in "${found[@]}"; do
    unit=$(basename "$path")
    systemctl disable --now "${unit%.d}" >/dev/null 2>&1 || true
    mv -T -- "$path" "$archive/$unit"
  done
  systemctl daemon-reload
  systemctl reset-failed 'tokens4patches-*.service' >/dev/null 2>&1 || true
  printf 'Moved the legacy system units to %s: %s\n' "$archive" "${found[*]}"
fi
printf 'Done. The Scanner stages panel in the private dashboard should no longer warn about Docker.\n'
