#!/usr/bin/env bash
# Shared helpers for the CodeCome runner. Sourced, never executed.
#
# Code (a checkout or an installed deployment) lives under APP. Project data
# (config, runs, targets, state and the CodeCome checkout) lives under ROOT.

set -euo pipefail

APP="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ROOT="${T4P_DATA_ROOT:-${XDG_STATE_HOME:-$HOME/.local/state}/tokens-4-patches}"
CODECOME_URL="${CODECOME_URL:-https://github.com/pruiz/CodeCome.git}"
CODECOME_DIR="${CODECOME_DIR:-$ROOT/codecome}"
TARGETS_DIR="${TARGETS_DIR:-$ROOT/targets}"
CONTEXT_CLONES_DIR="${CONTEXT_CLONES_DIR:-$ROOT/state/context-clones}"
RUNS_DIR="${RUNS_DIR:-$ROOT/runs}"
CLONE_DEPTH="${CLONE_DEPTH:-1}"
GITHUB_URL="${T4P_GITHUB_URL:-https://github.com}"

# Exit status that tells the scheduler a cycle could not start. Nothing was
# spent, so it retries sooner than after a cycle that failed midway.
UNAVAILABLE=78

log()   { printf '[%s] %s\n' "$(date -u +%H:%M:%SZ)" "$*" >&2; }
warn()  { printf '[%s] warning: %s\n' "$(date -u +%H:%M:%SZ)" "$*" >&2; }
die()   { log "error: $1"; exit "${2:-1}"; }

require_tools() {
  local tool
  for tool in "$@"; do
    command -v "$tool" >/dev/null 2>&1 || die "missing required tool: $tool" "$UNAVAILABLE"
  done
}

require_docker() {
  docker info >/dev/null 2>&1 || die "Docker is not reachable as $(id -un). Group membership reaches new sessions only; on the host run: sudo bash bootstrap/docker_access.sh" "$UNAVAILABLE"
}

# Each provider reads its key from its own variable. OpenCode calls the
# Z.AI Coding Plan key ZHIPU_API_KEY; the operator's .env names it ZAI_API_KEY.
provider_key_var() {
  case "$1" in
    zai-coding-plan/*) printf 'ZAI_API_KEY' ;;
    opencode-go/*) printf 'OPENCODE_API_KEY' ;;
    *) printf 'OPENROUTER_API_KEY' ;;
  esac
}

if [[ -n "${ZAI_API_KEY:-}" ]]; then
  export ZHIPU_API_KEY="$ZAI_API_KEY"
fi

# The dashboard can save keys in the app's SQLite database. Put those into the
# harness environment too; values already in the environment are never replaced.
if ! _saved_keys="$(python3 "$APP/scripts/providers.py" --data-root "$ROOT" --sh 2>/dev/null)"; then
  warn "could not load provider keys saved in the dashboard"
elif [[ -n "$_saved_keys" ]]; then
  eval "$_saved_keys"
fi
unset _saved_keys

# Keep disallowed entrypoints out of the harness environment as well as out of
# the model chains, so a disabled paid account cannot be used accidentally.
if _allowed_providers="$(python3 "$APP/scripts/model_config.py" --config "$ROOT/config/model.txt" allowed-providers 2>/dev/null)"; then
  for _provider_spec in \
    'openrouter:OPENROUTER_API_KEY:OPENROUTER_API_KEY' \
    'zai-coding-plan:ZAI_API_KEY:ZHIPU_API_KEY' \
    'opencode-go:OPENCODE_API_KEY:OPENCODE_API_KEY'; do
    IFS=: read -r _provider_id _secret_var _key_var <<< "$_provider_spec"
    if ! grep -Fxq -- "$_provider_id" <<< "$_allowed_providers"; then
      unset "$_secret_var" "$_key_var" 2>/dev/null || true
    fi
  done
  unset _provider_spec _provider_id _secret_var _key_var
fi
unset _allowed_providers

# Fail before anything is spent when the key for a model's entrypoint is missing.
has_key() {
  case "$1" in
    zai-coding-plan/*) [[ -n "${ZAI_API_KEY:-}" || -n "${ZHIPU_API_KEY:-}" ]] ;;
    opencode-go/*) [[ -n "${OPENCODE_API_KEY:-}" ]] ;;
    *) [[ -n "${OPENROUTER_API_KEY:-}" ]] ;;
  esac
}

require_key() {
  local name
  name="$(provider_key_var "$1")"
  has_key "$1" || die "$name is not set for model $1; add it in the dashboard or to ${XDG_CONFIG_HOME:-$HOME/.config}/tokens-4-patches/.env" "$UNAVAILABLE"
}

# One fallback chain for every phase unless a phase chain is saved. The model
# module prints the entrypoint-qualified form CodeCome expects, one per line,
# filtered by the provider allowlist and subscription-only fallback policy.
_model_chain_source="${CODECOME_MODELS:-}"
if [[ -z "$_model_chain_source" ]]; then
  _model_chain_source="$(python3 "$APP/scripts/model_config.py" --config "$ROOT/config/model.txt" show-chain 2>/dev/null || true)"
fi
if [[ -z "$_model_chain_source" ]]; then
  die "no allowed provider/model is configured; choose an allowed entrypoint and fallback in Settings → Provider access" "$UNAVAILABLE"
fi
read -r -a _selected_models <<< "$(printf '%s' "$_model_chain_source" | tr '\n' ' ')"
CODECOME_MODELS="$(python3 "$APP/scripts/model_config.py" --config "$ROOT/config/model.txt" resolve "${_selected_models[@]}" 2>/dev/null || true)"
unset _model_chain_source _selected_models
if [[ -z "$CODECOME_MODELS" ]]; then
  die "no allowed provider/model is configured; choose an allowed entrypoint and fallback in Settings → Provider access" "$UNAVAILABLE"
fi
CODECOME_MODEL="${CODECOME_MODELS%%$'\n'*}"

# CodeCome targets OpenCode 1.x (>=1.14.50), while the interactive OpenCode
# app may be 2.x. Keep a separate 1.x binary for harness processes and put an
# `opencode` symlink first on PATH only inside the runner.
_opencode_v1="${OPENCODE_V1_BIN:-}"
if [[ -z "$_opencode_v1" ]]; then
  for _cand in "$APP/runtime/opencode" /usr/local/bin/opencode1 "${HOME:-/root}/.opencode-v1/bin/opencode"; do
    if [[ -x "$_cand" ]]; then
      _opencode_v1="$_cand"
      break
    fi
  done
fi
if [[ -n "$_opencode_v1" && -x "$_opencode_v1" ]]; then
  if [[ "$(basename "$_opencode_v1")" == "opencode" ]]; then
    export PATH="$(dirname "$_opencode_v1"):$PATH"
  else
    mkdir -p "$ROOT/state/bin"
    ln -sfn "$_opencode_v1" "$ROOT/state/bin/opencode"
    export PATH="$ROOT/state/bin:$PATH"
  fi
  # OpenCode 1.x must not share its SQLite database or config with the 2.x app.
  _v1_home="$ROOT/state/opencode-v1"
  mkdir -p "$_v1_home/data" "$_v1_home/state" "$_v1_home/cache" "$_v1_home/config"
  export XDG_DATA_HOME="$_v1_home/data"
  export XDG_STATE_HOME="$_v1_home/state"
  export XDG_CACHE_HOME="$_v1_home/cache"
  export XDG_CONFIG_HOME="$_v1_home/config"
else
  warn "OpenCode 1.x not found; CodeCome requires >=1.14.50"
fi

safe_name() { printf '%s' "$1" | tr '/.' '--'; }

ensure_codecome() {
  # Parallel runs share one CodeCome checkout. Serialize the fetch/reset so a
  # second run cannot move the tree while the first is copying it.
  mkdir -p "$ROOT/state"
  (
    flock -x 9
    if [[ -d "$CODECOME_DIR/.git" ]]; then
      git -C "$CODECOME_DIR" fetch --quiet --depth 1 origin HEAD
      git -C "$CODECOME_DIR" reset --quiet --hard FETCH_HEAD
    else
      log "cloning CodeCome -> $CODECOME_DIR"
      git clone --quiet --depth 1 "$CODECOME_URL" "$CODECOME_DIR"
    fi
  ) 9>"$ROOT/state/codecome.lock"
}

remote_for() { printf '%s/%s.git' "$GITHUB_URL" "$1"; }

ensure_target_clone() {
  local slug="$1" safe dest
  safe="$(safe_name "$slug")"
  dest="$TARGETS_DIR/$safe"
  mkdir -p "$TARGETS_DIR"

  if [[ -d "$dest/.git" ]]; then
    log "fetching $slug"
    if [[ "$CLONE_DEPTH" == "0" ]]; then
      git -C "$dest" fetch --quiet --prune origin
      git -C "$dest" reset --quiet --hard "origin/HEAD"
    else
      git -C "$dest" fetch --quiet --depth 1 origin HEAD
      git -C "$dest" reset --quiet --hard FETCH_HEAD
    fi
  else
    log "cloning $slug"
    if [[ "$CLONE_DEPTH" == "0" ]]; then
      git clone --quiet "$(remote_for "$slug")" "$dest"
    else
      git clone --quiet --depth "$CLONE_DEPTH" "$(remote_for "$slug")" "$dest"
    fi
  fi
  printf '%s\n' "$dest"
}

workspace_for() {
  local dest="$RUNS_DIR/$(safe_name "$1")"
  mkdir -p "$dest"
  printf '%s\n' "$dest"
}

clear_snapshot() {
  local work="$1" compose="$work/sandbox/docker-compose.yml" service
  [[ -e "$work/src" ]] || return 0
  if rm -rf -- "$work/src" 2>/dev/null && [[ ! -e "$work/src" ]]; then
    return 0
  fi
  # Sandbox builds run as root and can leave root-owned files in src/. Clear
  # those through the workspace's own sandbox image when it is already built.
  # Take the service name from the generated compose file: CodeCome's templates
  # call it codecome-sandbox, and older builds of this runner hardcoded "app".
  if [[ -f "$compose" ]] && command -v docker >/dev/null 2>&1; then
    log "clearing root-owned files from the previous source snapshot"
    service="$( cd "$work/sandbox" && docker compose config --services 2>/dev/null | sed -n '1p' )"
    service="${service:-codecome-sandbox}"
    if ( cd "$work/sandbox" \
         && docker compose run --rm --no-deps --entrypoint sh "$service" -c 'rm -rf /workspace/src' ) >/dev/null 2>&1 \
       && [[ ! -e "$work/src" ]]; then
      return 0
    fi
    warn "could not clear $work/src through compose service '$service'"
  fi
  die "cannot clear $work/src; previous sandbox files are owned by another user (remove them as root and retry)"
}

snapshot_src() {
  local clone_dir="$1" work="$2"
  clear_snapshot "$work"
  rm -rf -- "$work/context"
  mkdir -p "$work/src"
  git -C "$clone_dir" archive --format=tar HEAD | tar -x -C "$work/src"
}

materialize_context() {
  # Related repositories are reference material under context/, never part of
  # src/. The module infers edges, applies declared overrides and writes the
  # note the phase prompt points at.
  local work="$1" slug="$2"
  python3 "$APP/scripts/relations.py" --data-root "$ROOT" --config "$ROOT/config/relations.json" \
    materialize --repo "$slug" --work "$work" --clones-dir "$CONTEXT_CLONES_DIR" \
    --github-url "$GITHUB_URL" --depth "${T4P_CONTEXT_DEPTH:-1}" \
    --clone-depth "$CLONE_DEPTH" --max-repos "${T4P_CONTEXT_MAX_REPOS:-12}" --json
}

copy_harness() {
  local work="$1"
  rsync -a --delete \
    --exclude '.git' --exclude '.venv' --exclude 'runs' --exclude 'tmp' \
    --exclude 'src' --exclude 'sandbox' --exclude 'itemdb' --exclude 'context' \
    --exclude '__pycache__' --exclude '.lock' --exclude '.lock.d' \
    --exclude 'meta.json' --exclude 'events.jsonl' \
    --exclude 'sandbox-isolation.json' \
    --exclude '.tools' --exclude '.pnpm-store' \
    --exclude '.cache' --exclude '.pytest_cache' \
    "$CODECOME_DIR/" "$work/"

  # New sandboxes must use this run's allocated port even when the agent does
  # not pass --var APP_PORT explicitly. The patch is skipped when the upstream
  # helper has changed in a way that no longer has the expected line.
  if [[ -f "$work/tools/sandbox-bootstrap.py" ]]; then
    python3 "$APP/scripts/sandbox_bootstrap_patch.py" "$work/tools/sandbox-bootstrap.py" >/dev/null \
      || warn "could not make sandbox bootstrap use the run's isolated port"
  fi

  # Share one managed CodeQL install across workspaces instead of downloading
  # the bundle into every repo workspace.
  mkdir -p "$ROOT/state/codeql-tools"
  if [[ ! -e "$work/.tools" && ! -L "$work/.tools" ]]; then
    ln -s "$ROOT/state/codeql-tools" "$work/.tools"
  fi

  if [[ ! -x "$work/.venv/bin/python3" ]]; then
    log "initialising CodeCome venv in $work"
    ( cd "$work" && make init ) || die "CodeCome initialization failed"
  fi
  # Do not silently disable CodeQL when its installation is missing.
  if [[ ! -f "$work/.tools/codeql/.disabled" \
        && ! -x "$work/.tools/codeql/linux64/current/codeql" ]]; then
    log "CodeQL missing; installing it for this workspace"
    ( cd "$work" && make init ) || die "CodeQL initialization failed"
  fi
}

prepare_opencode_config() {
  local work="$1" dir name
  mkdir -p "$ROOT/state/opencode-configs"
  dir="$(mktemp -d "$ROOT/state/opencode-configs/run.XXXXXXXX")"
  python3 - "$work/opencode.json" "$dir/opencode.json" <<'PY'
import json, pathlib, sys
source, dest = map(pathlib.Path, sys.argv[1:])
config = json.loads(source.read_text()) if source.is_file() else {}
if not isinstance(config, dict):
    raise ValueError("OpenCode config must be an object")
config["plugin"] = []
dest.write_text(json.dumps(config, indent=2) + "\n")
PY
  for name in agents skills commands tools; do
    if [[ -d "$work/.opencode/$name" ]]; then
      ln -s "$work/.opencode/$name" "$dir/$name"
    fi
  done
  export OPENCODE_CONFIG_DIR="$dir"
  export OPENCODE_DISABLE_PROJECT_CONFIG=1
  unset OPENCODE_CONFIG OPENCODE_CONFIG_CONTENT
  log "using isolated OpenCode config (workspace plugins temporarily disabled)"
}

write_meta() {
  local work="$1" slug="$2" clone="${3:-}" commit=""
  if [[ -n "$clone" ]]; then
    commit="$(git -C "$clone" rev-parse HEAD 2>/dev/null || true)"
  fi
  python3 - "$work/meta.json" "$slug" "$CODECOME_MODELS" "$commit" <<'PY'
import datetime, json, pathlib, sys
path, slug, models, commit = sys.argv[1:5]
models = [line for line in models.splitlines() if line.strip()]
related = []
index = pathlib.Path(path).parent / "context/index.json"
try:
    data = json.loads(index.read_text(encoding="utf-8"))
    related = [{"repo": item["repo"], "commit": item.get("commit", ""),
                "kind": item.get("kind", ""), "direction": item.get("direction", ""),
                "validation": item.get("validation", "static")}
               for item in data.get("repos", []) if isinstance(item, dict)
               and isinstance(item.get("repo"), str)]
except (OSError, ValueError):
    pass
json.dump(
    {
        "repo": slug,
        "commit": commit,
        "model": models[0] if models else "",
        "models": models,
        "related": related,
        "started_at": datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds"),
        "host": __import__("socket").gethostname(),
    },
    open(path, "w", encoding="utf-8"),
    indent=2,
)
PY
}

emit_event() {
  local work="$1" phase="$2" state="$3" code="${4:-0}"
  printf '{"ts":"%s","phase":"%s","state":"%s","exit":%s}\n' \
    "$(date -u +%FT%TZ)" "$phase" "$state" "$code" >> "$work/events.jsonl"
}

phase_limit_failure() {
  local work="$1" phase="$2"
  python3 "$APP/scripts/provider_limit.py" --work "$work" --phase "$phase"
}

run_phase() {
  local work="$1" phase="$2" target
  case "$phase" in
    1) target="phase-1" ;;
    2) target="phase-2" ;;
    3) target="phase-3" ;;
    4) target="validate-all" ;;
    5) target="exploit-all" ;;
    6) target="phase-6" ;;
    *) die "unknown phase '$phase' (expected 1..6)" ;;
  esac

  log "phase $phase -> make $target"
  emit_event "$work" "$phase" "running" 0
  local rc=0
  ( cd "$work" && CODECOME_MODEL="$CODECOME_MODEL" make "$target" ) 9>&- 8>&- || rc=$?
  if [[ "$rc" -eq 0 ]]; then
    emit_event "$work" "$phase" "done" 0
  else
    emit_event "$work" "$phase" "failed" "$rc"
    return "$rc"
  fi
}
