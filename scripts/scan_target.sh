#!/usr/bin/env bash
# Run one target through the CodeCome phases inside its sandbox.
#   T4P_DATA_ROOT=/srv/tokens-4-patches scripts/scan_target.sh owner/name "1 2 3"
# Add --prepare-only to build the workspace and stop before any agent runs.
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/scan_lib.sh"

require_tools git rsync make python3 flock
slug='' args=() prepare_only=0
for arg in "$@"; do
  case $arg in
    --prepare-only) prepare_only=1 ;;
    -*) die "unknown option: $arg (expected --prepare-only)" ;;
    *) args+=("$arg") ;;
  esac
done
slug="${args[0]:-}"
[[ -n "$slug" ]] || die 'usage: scan_target.sh <owner/repo> ["1 2 3"] [--prepare-only]'
phases="${args[1]:-${PHASES:-1 2 3}}"
slug="$(PYTHONPATH="$APP/scripts" python3 -c 'import sys, repo_config; print(repo_config.normalize(sys.argv[1]))' "$slug" 2>/dev/null)" \
  || die 'expected owner/name'

# Resolve once per run. Explicit phases keep their precedence; automatic cycles
# and a target's saved selection replace them.
scan_file="${T4P_SCAN_CONFIG_FILE:-$ROOT/config/scan-overrides.json}"
if [[ -f "$scan_file" ]]; then
  scan=(--config "$scan_file" --repo "$slug" --phases "$phases")
  if [[ "${T4P_USE_TARGET_PHASES:-0}" == 1 ]]; then scan+=(--target-phases); fi
  resolved="$(python3 "$APP/scripts/scan_config.py" "${scan[@]}" --sh)"
  eval "$resolved"   # sets phases and phase_models[...]
fi

work="$(workspace_for "$slug")"

# One writer per workspace. Findings live in shared files. flock releases
# automatically if the runner is killed, which matters for a continuous loop.
lock="$work/.lock"
exec 9>"$lock"
flock -n 9 || die "another run is already active for $slug (lock: $lock)"

# Docker Compose uses the project name for container, network and volume
# ownership. Give every target its own project so a second run cannot tear
# down or recreate the first one's sandbox. A new sandbox also gets a free
# host port; an existing sandbox keeps the port its own scripts use.
PROMPT_EXTRA_BASE="${PROMPT_EXTRA:-}"
sandbox_port_lock=0
lock_sandbox_port() {
  local port="${T4P_SANDBOX_LOCK_PORT:-0}"
  [[ "$port" != 0 && "$port" != "$sandbox_port_lock" ]] || return 0
  if (( sandbox_port_lock != 0 )); then exec 8>&-; fi
  mkdir -p "$ROOT/state"
  sandbox_port_lock="$port"
  exec 8>"$ROOT/state/sandbox-port-$port.lock"
  if ! flock -n 8; then
    log "waiting for sandbox host port $port to be free"
    flock 8
  fi
}
sandbox_isolation() {
  local values
  values="$(python3 "$APP/scripts/sandbox_isolation.py" --work "$work" --repo "$slug" shell ${1:+--new-run})" \
    || die "could not isolate the Docker sandbox for $slug"
  eval "$values"
  export COMPOSE_PROJECT_NAME="$T4P_SANDBOX_PROJECT"
  export T4P_SANDBOX_PROJECT T4P_SANDBOX_APP_PORT T4P_SANDBOX_LOCK_PORT
  if [[ "$T4P_SANDBOX_MODE" == generated ]]; then
    export APP_PORT="$T4P_SANDBOX_APP_PORT"
    local note="Sandbox isolation: keep Docker Compose project $T4P_SANDBOX_PROJECT and APP_PORT=$T4P_SANDBOX_APP_PORT. Use that port for both the published host port and the application container port, and do not publish any other host port."
    PROMPT_EXTRA="${PROMPT_EXTRA_BASE:+$PROMPT_EXTRA_BASE$'\n'}$note"
  else
    unset APP_PORT
    PROMPT_EXTRA="$PROMPT_EXTRA_BASE"
  fi
  if [[ -n "${PROMPT_EXTRA:-}" ]]; then export PROMPT_EXTRA; else unset PROMPT_EXTRA; fi
  lock_sandbox_port
}
sandbox_isolation --new-run

clone_dir="$(ensure_target_clone "$slug")"
ensure_codecome
snapshot_src "$clone_dir" "$work"
mkdir -p "$work/tmp"
if context_json="$(materialize_context "$work" "$slug" 2>>"$work/tmp/relations.log")"; then
  context_note="$(python3 -c 'import json,sys; print(json.load(sys.stdin).get("note") or "")' <<<"$context_json" 2>/dev/null || true)"
  context_count="$(python3 -c 'import json,sys; print(len(json.load(sys.stdin).get("repos") or []))' <<<"$context_json" 2>/dev/null || echo 0)"
  if [[ -n "$context_note" && -f "$context_note" && "$context_count" != 0 ]]; then
    export PROMPT_EXTRA_FILE="$context_note"
    context_instruction="Read itemdb/notes/related-repositories.md before Phase 2. Related repositories under context/ are read-only reference, not audit targets. src/ is the only repository that may produce findings; cite related code as context/<owner>/<name>/path:line and mark cross-boundary findings with related_repos and cross_repo."
    PROMPT_EXTRA_BASE="${PROMPT_EXTRA_BASE:+$PROMPT_EXTRA_BASE$'\n'}$context_instruction"
    PROMPT_EXTRA="$PROMPT_EXTRA_BASE"
    log "related repositories: $context_count"
  else
    unset PROMPT_EXTRA_FILE
  fi
else
  warn "could not resolve related repositories (continuing without context)"
  rm -f -- "$work/itemdb/notes/related-repositories.md"
  unset PROMPT_EXTRA_FILE
fi
if [[ -n "${PROMPT_EXTRA:-}" ]]; then export PROMPT_EXTRA; fi
copy_harness "$work"
prepare_opencode_config "$work"

# Publish this attempt only after the workspace is ready. A preparation
# failure must not hide the previous interrupted stage, so it can be retried.
write_meta "$work" "$slug" "$clone_dir"
emit_event "$work" "" "running" 0
initializing=1
attempted=0
context_services_started=0
stop_context_services() {
  if (( context_services_started )) || [[ -f "$work/context/services.json" ]]; then
    python3 "$APP/scripts/context_services.py" --data-root "$ROOT" stop \
      --work "$work" --repo "$slug" --project "${T4P_SANDBOX_PROJECT:-}" >/dev/null 2>&1 \
      || warn "could not stop the related services for $slug"
    context_services_started=0
  fi
}
start_context_services() {
  (( context_services_started )) && return 0
  mkdir -p "$work/tmp"
  if python3 "$APP/scripts/context_services.py" --data-root "$ROOT" start \
      --work "$work" --repo "$slug" --project "${T4P_SANDBOX_PROJECT:-}" \
      --timeout "${T4P_CONTEXT_HEALTH_TIMEOUT:-60}" >>"$work/tmp/context-services.log" 2>&1; then
    context_services_started=1
    log "related services are ready (see itemdb/notes/related-repositories.md)"
    return 0
  fi
  warn "related services did not start; continuing with static validation"
  return 1
}
finish_run() {
  local rc=$?
  stop_context_services
  if (( initializing && rc != 0 )); then emit_event "$work" "" "failed" "$rc"; fi
  # Record completion (including failure) so the next cycle moves on to the
  # targets this one did not reach. A killed run skips this and stays oldest.
  if (( attempted )); then
    python3 "$APP/scripts/scan_order.py" --data-root "$ROOT" record \
      --repo "$slug" --status "$rc" >/dev/null 2>&1 \
      || warn "could not record the scan order for $slug"
  fi
}
trap finish_run EXIT

log "workspace: $work"
log "models: $(printf '%s' "$CODECOME_MODELS" | tr '\n' ' ')"
log "phases: $phases"
if (( prepare_only )); then
  log "workspace prepared; no phase was run (--prepare-only)"
  exit 0
fi
initializing=0
require_docker
attempted=1

for p in $phases; do
  # Phase 1 may have created or regenerated the sandbox. Adopt its port if it
  # made a self-consistent choice, and repair the project name after any
  # regeneration before the next phase starts.
  sandbox_isolation
  # Runtime validation needs the other side of a declared edge. Start those
  # services lazily, once, immediately before the first validation phase.
  if [[ "$p" == 4 || "$p" == 5 ]]; then start_context_services || true; fi
  # Saved phase models are already entrypoint-qualified, in priority order.
  # Resolve them through the provider allowlist and fallback policy before
  # trying any model.
  if [[ -n "${phase_models[$p]:-}" ]]; then
    read -r -a raw_chain <<< "${phase_models[$p]}"
  else
    read -r -a raw_chain <<< "$(printf '%s' "$CODECOME_MODELS" | tr '\n' ' ')"
  fi
  resolved_chain="$(python3 "$APP/scripts/model_config.py" --config "$ROOT/config/model.txt" \
    resolve "${raw_chain[@]}" 2>/dev/null || true)"
  read -r -a chain <<< "$(printf '%s' "$resolved_chain" | tr '\n' ' ')"
  if (( ${#chain[@]} == 0 )); then
    log "phase $p has no allowed provider/model; stopping (workspace kept for inspection)"
    exit 1
  fi
  phase_ok=0 keyed=0 attempt=0
  for phase_model in "${chain[@]}"; do
    attempt=$((attempt + 1))
    if ! has_key "$phase_model"; then
      warn "phase $p: no key for $phase_model; skipping it"
      continue
    fi
    keyed=1
    log "phase $p model: $phase_model (attempt $attempt/${#chain[@]})"
    if CODECOME_MODEL="$phase_model" run_phase "$work" "$p"; then
      phase_ok=1
      break
    fi
    if phase_limit_failure "$work" "$p"; then
      warn "phase $p hit a provider limit on $phase_model; trying the next model"
      continue
    fi
    log "phase $p failed for $slug on $phase_model (not a provider limit); stopping (workspace kept for inspection)"
    exit 1
  done
  if (( phase_ok == 0 )); then
    if (( keyed == 0 )); then
      # Report the same actionable key error the single-model runner used.
      require_key "${chain[0]}"
    fi
    log "phase $p exhausted its model chain for $slug; stopping (workspace kept for inspection)"
    exit 1
  fi
done

log "done: $slug"
