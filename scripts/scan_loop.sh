#!/usr/bin/env bash
# Continuous scanner. Reads config/schedule.json every few seconds, runs every
# target with the configured phases, then prepares or sends eligible reports.
# Started by systemd as tokens-4-patches-scan.service, or in the foreground
# with `t4p scan`. It idles while schedule.enabled is false.
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/scan_lib.sh"

require_tools python3 flock
POLL_SECONDS="${T4P_POLL_SECONDS:-10}"
RETRY_SECONDS="${T4P_RETRY_SECONDS:-600}"
# How often to refresh the provider model lists the private dashboard shows.
CATALOG_SECONDS="${T4P_CATALOG_SECONDS:-600}"
# The quota changes as work runs; the monitor API is cheap but not free.
USAGE_SECONDS="${T4P_USAGE_SECONDS:-60}"

STATE="$ROOT/state"
SCHEDULE="$ROOT/config/schedule.json"
REQUESTS="$STATE/run-now"
mkdir -p "$STATE"

# One loop at a time. The lock is released automatically on exit or crash.
exec 9>"$STATE/loop.lock"
if ! flock -n 9; then
  log "another scanner loop is already running; exiting"
  exit 1
fi
if [[ -n "${NOTIFY_SOCKET:-}" ]]; then systemd-notify --ready; fi

stop=0
trap 'stop=1; log "stop requested"' TERM INT

last_run=0
last_exit=0
next_run=0
last_enabled=""
last_interval=""

load_cfg() {
  local cfg
  if ! cfg="$(python3 "$APP/scripts/schedule_config.py" --config "$SCHEDULE" sh 2>/dev/null)"; then
    warn "cannot read $SCHEDULE"
    return 1
  fi
  eval "$cfg"
}

write_state() {
  local status="$1" rc="${2:-0}" enabled_json
  [[ "$enabled" == true ]] && enabled_json=true || enabled_json=false
  printf '{"ts":"%s","status":"%s","last_exit":%s,"last_run":%s,"next_run":%s,"interval_minutes":%s,"phases":"%s","jobs":%s,"enabled":%s}\n' \
    "$(date -u +%FT%TZ)" "$status" "$rc" "$last_run" "$next_run" "$interval_minutes" "$phases" "$jobs" "$enabled_json" \
    > "$STATE/loop.json.tmp"
  mv -f "$STATE/loop.json.tmp" "$STATE/loop.json"
}

refresh_models() {
  # This service holds the provider keys, so it keeps the model lists current.
  # The module refreshes only what is due (about once a day per provider).
  python3 "$APP/scripts/model_catalog.py" --data-root "$ROOT" \
    || warn "could not refresh the model lists (continuing)"
}

refresh_usage() {
  # The review service deliberately runs without provider keys, so cache the
  # entrypoint quotas here for the admin dashboard to read.
  python3 "$APP/scripts/zai_usage.py" --data-root "$ROOT" >/dev/null \
    || warn "could not refresh the Z.AI plan usage (continuing)"
  python3 "$APP/scripts/opencode_go_usage.py" --data-root "$ROOT" >/dev/null \
    || warn "could not refresh the OpenCode Go usage (continuing)"
}

submit_step() {
  local args=(--data-root "$ROOT" --mode "$advisory_mode" --limit "$max_advisories_per_cycle") mode=live
  if [[ "$advisory_dry_run" == true ]]; then args+=(--dry-run); mode=preview; fi
  log "submission step ($mode, at most $max_advisories_per_cycle)"
  python3 "$APP/scripts/review_submission.py" "${args[@]}"
}

run_cycle() {
  local rc=0
  log "cycle start: phases='$phases' jobs=$jobs"
  mkdir -p "$STATE"
  printf '[]\n' > "$STATE/cycle-queue.json.tmp"
  mv -f "$STATE/cycle-queue.json.tmp" "$STATE/cycle-queue.json"
  next_run=$(( $(date +%s) + interval_minutes * 60 ))
  write_state running 0

  rc=0
  ( cd "$ROOT" && JOBS="$jobs" T4P_CYCLE_QUEUE_FILE="$STATE/cycle-queue.json" bash "$APP/scripts/scan_cycle.sh" "$phases" ) || rc=$?
  last_exit=$rc
  if (( rc == UNAVAILABLE )); then
    warn "the cycle could not start: a required tool, Docker or a provider API key is unavailable"
  elif (( rc != 0 )); then
    warn "scanner cycle exited $rc (continuing)"
  fi
  if [[ "$submit_advisories" == true ]]; then
    submit_step || warn "submission step failed (continuing)"
  fi

  last_run=$(date +%s)
  if (( rc == UNAVAILABLE )); then next_run=$(( last_run + RETRY_SECONDS )); else next_run=$(( last_run + interval_minutes * 60 )); fi
  write_state done "$rc"
  log "cycle done (exit $rc); next run at $(date -u -d "@$next_run" +%Y-%m-%dT%H:%M:%SZ)"
}

# Manual runs queued from the dashboard. The scanner service is the only
# process with provider keys, so it claims and runs each request itself.
run_requested() {
  [[ -d "$REQUESTS" ]] || return 0
  find "$REQUESTS" -maxdepth 1 -type f -mmin +60 -delete 2>/dev/null || true
  mkdir -p "$RUNS_DIR"
  local marker slug current_repos request_phases resume
  local -a batch_slugs=() batch_phases=() batch_resume=()
  for marker in "$REQUESTS"/*; do
    [[ -f "$marker" ]] || continue
    slug="$(head -n 1 -- "$marker" 2>/dev/null || true)"
    request_phases="$(sed -n 's/^phases=//p' "$marker" 2>/dev/null | head -n 1 || true)"
    resume="$(sed -n 's/^resume=//p' "$marker" 2>/dev/null | head -n 1 || true)"
    rm -f -- "$marker"
    if [[ -z "$slug" ]]; then
      warn "skipping empty manual run request"
      continue
    fi
    if ! current_repos="$(python3 "$APP/scripts/repo_config.py" --config "$ROOT/config/repos.txt" list)" \
       || ! grep -Fxq -- "$slug" <<< "$current_repos"; then
      warn "skipping manual run of $slug: no longer in the target list"
      continue
    fi
    if [[ -n "$request_phases" ]] && ! request_phases="$(PYTHONPATH="$APP/scripts" python3 -c \
         'import schedule_config, sys; print(schedule_config.phases(sys.argv[1], True))' "$request_phases" 2>/dev/null)"; then
      warn "skipping manual run of $slug: invalid phases"
      continue
    fi
    batch_slugs+=("$slug")
    batch_phases+=("$request_phases")
    batch_resume+=("$resume")
  done

  local total=${#batch_slugs[@]} batch="${jobs:-1}" index j pid rc
  (( total > 0 )) || return 0
  local -a pids=() pid_slugs=()
  for (( index=0; index<total; index+=batch )); do
    pids=()
    pid_slugs=()
    for (( j=index; j<index+batch && j<total; j++ )); do
      slug="${batch_slugs[$j]}"
      request_phases="${batch_phases[$j]}"
      resume="${batch_resume[$j]}"
      if [[ -n "$request_phases" && "$resume" == 1 ]]; then
        log "resuming interrupted run of $slug (phases '$request_phases')"
      else
        log "manual run requested from the dashboard: $slug (phases '$phases')"
      fi
      python3 -c 'import json, sys; print(json.dumps(sys.argv[1:]))' "${batch_slugs[@]:$j}" \
        > "$STATE/cycle-queue.json.tmp" \
        && mv -f "$STATE/cycle-queue.json.tmp" "$STATE/cycle-queue.json"
      write_state running 0
      if [[ -n "$request_phases" ]]; then
        T4P_USE_TARGET_PHASES=0 bash "$APP/scripts/scan_target.sh" "$slug" "$request_phases" \
          >>"$RUNS_DIR/runner.log" 2>&1 &
      else
        T4P_USE_TARGET_PHASES=1 bash "$APP/scripts/scan_target.sh" "$slug" "$phases" \
          >>"$RUNS_DIR/runner.log" 2>&1 &
      fi
      pids+=("$!")
      pid_slugs+=("$slug")
    done
    for j in "${!pids[@]}"; do
      rc=0
      wait "${pids[$j]}" || rc=$?
      log "manual run of ${pid_slugs[$j]} finished (exit $rc)"
    done
  done
  printf '[]\n' > "$STATE/cycle-queue.json.tmp" \
    && mv -f "$STATE/cycle-queue.json.tmp" "$STATE/cycle-queue.json"
}

# Pick up where the last loop left off across service restarts.
if [[ -r "$STATE/loop.json" ]]; then
  previous="$(python3 -c '
import json, sys
try:
    saved = json.load(open(sys.argv[1]))
except (OSError, ValueError):
    saved = {}
saved = saved if isinstance(saved, dict) else {}
run, code = saved.get("last_run", 0), saved.get("last_exit", 0)
print(run if type(run) is int and run >= 0 else 0, code if type(code) is int else 0)
' "$STATE/loop.json" 2>/dev/null || echo '0 0')"
  read -r last_run last_exit <<< "$previous"
fi

log "scanner loop started (pid $$); schedule=$SCHEDULE"

# A service restart can kill a phase in progress. When automatic scanning is
# enabled, continue those targets from the phase that was interrupted.
if load_cfg && [[ "$enabled" == true ]]; then
  python3 "$APP/scripts/scan_resume.py" --data-root "$ROOT" --queue-all \
    || warn "could not queue interrupted runs (continuing)"
fi

last_models=0
last_usage=0
while (( stop == 0 )); do
  now_ns="$(date +%s%N)"
  if (( CATALOG_SECONDS > 0 && now_ns - last_models >= CATALOG_SECONDS * 1000000000 )); then
    refresh_models
    last_models="$(date +%s%N)"
  fi
  if (( USAGE_SECONDS > 0 && now_ns - last_usage >= USAGE_SECONDS * 1000000000 )); then
    refresh_usage
    last_usage="$(date +%s%N)"
  fi
  if ! load_cfg; then
    sleep "$POLL_SECONDS" || true
    continue
  fi

  if [[ "$last_interval" != "$interval_minutes" ]]; then
    log "interval: ${interval_minutes}m, phases: '$phases', jobs: $jobs"
    last_interval="$interval_minutes"
  fi

  run_requested

  if [[ "$enabled" != true ]]; then
    if [[ "$last_enabled" != false ]]; then
      log "scanner paused; enable it in the private dashboard"
      next_run=0
      write_state disabled 0
      last_enabled=false
    fi
    sleep "$POLL_SECONDS" || true
    continue
  fi

  if [[ "$last_enabled" != true ]]; then
    log "scanner enabled"
    last_enabled=true
  fi

  current="$(date +%s)"
  if (( last_run == 0 )); then
    if [[ "$run_on_start" == true ]]; then
      run_cycle
      continue
    fi
    last_run="$current"
  fi

  # A cycle that could not start spent nothing and is retried sooner.
  limit=$(( interval_minutes * 60 ))
  if (( last_exit == UNAVAILABLE )); then limit=$RETRY_SECONDS; fi
  if (( current - last_run >= limit )); then
    run_cycle
  else
    next_run=$(( last_run + limit ))
    write_state waiting "$last_exit"
  fi

  sleep "$POLL_SECONDS" || true
done

log "scanner loop stopped"
