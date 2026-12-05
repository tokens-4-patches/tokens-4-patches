#!/usr/bin/env bash
# Run every target in config/repos.txt once. JOBS sets how many run at once.
#   T4P_DATA_ROOT=/srv/tokens-4-patches scripts/scan_cycle.sh "1 2 3"
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/scan_lib.sh"

require_tools git python3 flock
phases="${1:-${PHASES:-1 2 3}}"
jobs="${JOBS:-1}"
list_file="$ROOT/config/repos.txt"

[[ -r "$list_file" ]] || die "missing $list_file" "$UNAVAILABLE"
mkdir -p "$RUNS_DIR"

# Least recently completed first, so an interrupted cycle resumes with the
# targets it did not reach instead of starting from the top of the file.
# Fall back to configuration order when no saved history is readable.
mapfile -t repos < <(
  python3 "$APP/scripts/scan_order.py" --data-root "$ROOT" order --config "$list_file" \
    || python3 "$APP/scripts/repo_config.py" --config "$list_file" list
)
(( ${#repos[@]} > 0 )) || die "no targets in $list_file"

log "running ${#repos[@]} targets, JOBS=$jobs, phases=$phases"

write_queue() {
  [[ -n "${T4P_CYCLE_QUEUE_FILE:-}" ]] || return 0
  python3 -c 'import json, sys; print(json.dumps(sys.argv[1:]))' "$@" > "$T4P_CYCLE_QUEUE_FILE.tmp" \
    && mv -f "$T4P_CYCLE_QUEUE_FILE.tmp" "$T4P_CYCLE_QUEUE_FILE"
}
write_queue "${repos[@]}" || warn "could not publish cycle queue"
running=0
for index in "${!repos[@]}"; do
  slug="${repos[$index]}"
  # A target may have been removed while this cycle was waiting for a slot.
  if ! current_repos="$(python3 "$APP/scripts/repo_config.py" --config "$list_file" list)" \
     || ! grep -Fxq -- "$slug" <<< "$current_repos"; then
    warn "skipping $slug: no longer in the target list"
    write_queue "${repos[@]:$((index + 1))}" || warn "could not update cycle queue"
    continue
  fi
  T4P_USE_TARGET_PHASES=1 bash "$APP/scripts/scan_target.sh" "$slug" "$phases" >>"$RUNS_DIR/runner.log" 2>&1 &
  write_queue "${repos[@]:$((index + 1))}" || warn "could not update cycle queue"
  running=$(( running + 1 ))
  if (( running >= jobs )); then
    wait -n || true
    running=$(( running - 1 ))
  fi
done

wait || true
log "all targets finished (see $RUNS_DIR/runner.log)"
