"""Provider model catalogs, cached on disk and refreshed about once a day.

The admin UI only ever reads the cache, so opening a page never waits on a
provider and a refresh button is unnecessary.  A background worker refreshes
each provider when its list is older than a day, backs off after failures
(1 h doubling to at most once a day), and never runs two requests for the
same provider at once.  OpenRouter's catalog is public; Z.AI lists the models
of a coding plan only for its key.  The cache holds model names and whether
a key is present, never a key itself: the scanner service, which has the
keys, refreshes it, and the private dashboard only reads it.
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
import random
import tempfile
import threading
import urllib.error
import urllib.request
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import providers

REFRESH_INTERVAL = timedelta(days=1)
REFRESH_JITTER = timedelta(hours=2)
MIN_RETRY = timedelta(hours=1)
MAX_RETRY = timedelta(days=1)
# A saved key asks for a fresh list, but never more often than this.
FORCED_LIMIT = timedelta(minutes=1)
POLL_SECONDS = 60
TIMEOUT = 10
MAX_RESPONSE = 8 * 1024 * 1024

OPENROUTER_URL = "https://openrouter.ai/api/v1/models"
ZAI_URL = "https://api.z.ai/api/coding/paas/v4/models"
OPENCODE_GO_URL = "https://opencode.ai/inference/go/v1/models"


class CatalogError(RuntimeError):
    """A fetch failed.  The message is safe to show: no response bodies."""

    def __init__(self, message: str, retry_after: timedelta | None = None):
        super().__init__(message)
        self.retry_after = retry_after


class KeyRequired(Exception):
    """The provider lists its models only for a valid key, and none is set."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Never forward a provider key to a redirect destination.
        return None


def _get(url: str, key: str) -> object:
    headers = {"Accept": "application/json", "User-Agent": "tokens-4-patches"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=TIMEOUT) as response:
            raw = response.read(MAX_RESPONSE + 1)
    except urllib.error.HTTPError as exc:
        retry_after = _retry_after(exc.headers.get("Retry-After") if exc.headers else None)
        code = exc.code
        exc.close()
        if code in (401, 403):
            raise CatalogError(f"The provider rejected the API key (HTTP {code}).", retry_after) from None
        raise CatalogError(f"The provider returned HTTP {code}.", retry_after) from None
    # HTTPException covers a truncated or malformed response, which is not an OSError.
    except (OSError, ValueError, http.client.HTTPException):
        raise CatalogError("Could not reach the provider.") from None
    if len(raw) > MAX_RESPONSE:
        raise CatalogError("The provider's response was too large.")
    try:
        return json.loads(raw)
    except (ValueError, UnicodeError):
        raise CatalogError("The provider returned an unexpected response.") from None


def _retry_after(value) -> timedelta | None:
    if not value:
        return None
    try:
        return timedelta(seconds=int(value))
    except OverflowError:
        return None    # more seconds than a timedelta can hold
    except (TypeError, ValueError):
        pass
    try:
        return parsedate_to_datetime(value) - datetime.now(timezone.utc)
    except (TypeError, ValueError, IndexError):
        return None


def _named(model_id: str, name) -> dict:
    return {"id": model_id, "name": name if isinstance(name, str) and 0 < len(name) <= 200 else model_id}


def _openrouter(payload) -> list[dict]:
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise ValueError("invalid response")
    models, seen = [], set()
    for entry in payload["data"]:
        if not isinstance(entry, dict) or not isinstance(entry.get("id"), str):
            continue
        slug = entry["id"]
        if not providers.valid_model("openrouter", slug) or slug in seen:
            continue
        architecture = entry.get("architecture")
        outputs = architecture.get("output_modalities") if isinstance(architecture, dict) else None
        # Leave out models that cannot answer in text (image and audio generators).
        if isinstance(outputs, list) and outputs and "text" not in outputs:
            continue
        models.append(_named(slug, entry.get("name")))
        seen.add(slug)
    return models


def _zai(payload) -> list[dict]:
    data = payload.get("data") if isinstance(payload, dict) else payload
    if not isinstance(data, list):
        raise ValueError("invalid response")
    models, seen = [], set()
    for entry in data:
        if isinstance(entry, str):
            entry = {"id": entry}
        if not isinstance(entry, dict) or not isinstance(entry.get("id"), str):
            continue
        model_id = entry["id"].strip()
        if not providers.valid_model("zai-coding-plan", model_id) or model_id in seen:
            continue
        models.append(_named(model_id, entry.get("name") or entry.get("display_name")))
        seen.add(model_id)
    return models


def _opencode_go(payload) -> list[dict]:
    data = payload.get("data") if isinstance(payload, dict) else payload
    if not isinstance(data, list):
        raise ValueError("invalid response")
    models, seen = [], set()
    for entry in data:
        if not isinstance(entry, dict) or not isinstance(entry.get("id"), str):
            continue
        model_id = entry["id"].strip()
        if not providers.valid_model("opencode-go", model_id) or model_id in seen:
            continue
        models.append(_named(model_id, entry.get("name")))
        seen.add(model_id)
    return models


def fetch_openrouter(key: str = "") -> list[dict]:
    """OpenRouter's public catalog; the key is optional."""
    try:
        return _openrouter(_get(OPENROUTER_URL, key))
    except ValueError:
        raise CatalogError("OpenRouter returned an unexpected model list.") from None


def fetch_zai(key: str) -> list[dict]:
    """The models a Z.AI Coding Plan key can use."""
    if not key:
        raise KeyRequired()
    try:
        return _zai(_get(ZAI_URL, key))
    except ValueError:
        raise CatalogError("Z.AI returned an unexpected model list.") from None


def fetch_opencode_go(key: str = "") -> list[dict]:
    """OpenCode Go's public catalog; a key narrows it to the workspace's plan."""
    try:
        return _opencode_go(_get(OPENCODE_GO_URL, key))
    except ValueError:
        raise CatalogError("OpenCode Go returned an unexpected model list.") from None


def default_configured() -> dict[str, Callable[[], bool]]:
    """Whether each provider's key is in the environment."""
    return {provider_id: (lambda provider=provider: providers.configured(provider))
            for provider_id, provider in providers.PROVIDERS.items()}


def default_fetchers() -> dict[str, Callable[[], list[dict]]]:
    """Fetchers that read each provider's key from the environment when they run."""
    def read(provider_id: str) -> str:
        return providers.key(providers.PROVIDERS[provider_id])

    return {
        "openrouter": lambda: fetch_openrouter(read("openrouter")),
        "zai-coding-plan": lambda: fetch_zai(read("zai-coding-plan")),
        "opencode-go": lambda: fetch_opencode_go(read("opencode-go")),
    }


def default_path(data_root: Path) -> Path:
    """The cache lives with the other generated state of a data root."""
    return Path(data_root) / "state" / "model-catalog.json"


def read_snapshot(data_root: Path) -> dict:
    """What the dashboard shows: the saved cache, read fresh on each request."""
    return Catalog(default_path(data_root), {}).snapshot()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _stamp(value: datetime | None) -> str | None:
    return value.isoformat(timespec="seconds") if value else None


def _parse(value) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _blank() -> dict:
    return {"models": [], "fetched_at": None, "due_at": None, "last_attempt": None,
            "error": None, "failures": 0, "waiting_for_key": False, "key_configured": None,
            "refreshing": False}


class Catalog:
    """Cached model lists for every provider, updated by one worker thread."""

    def __init__(self, path: Path, fetchers: dict[str, Callable[[], list[dict]]],
                 configured: dict[str, Callable[[], bool]] | None = None):
        self._path = Path(path)
        self._fetchers = dict(fetchers)
        self._configured = dict(configured or {})
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._entries = self._load()

    # --- reading ---------------------------------------------------------

    def snapshot(self) -> dict:
        """Everything the UI needs; never performs network I/O."""
        with self._lock:
            return {"providers": {
                provider_id: {
                    "label": providers.PROVIDERS[provider_id].label if provider_id in providers.PROVIDERS else provider_id,
                    "models": list(entry["models"]),
                    "fetched_at": _stamp(entry["fetched_at"]),
                    "refreshing": entry["refreshing"],
                    "error": entry["error"],
                    "waiting_for_key": entry["waiting_for_key"],
                    "key_configured": entry["key_configured"],
                } for provider_id, entry in self._entries.items()
            }}

    # --- requesting ------------------------------------------------------

    def request(self, provider_id: str, *, force: bool = False) -> None:
        """Ask the worker to refresh ``provider_id`` (now, when ``force``)."""
        with self._lock:
            entry = self._entries.get(provider_id)
            if entry is None:
                return
            if force:
                recent = entry["last_attempt"]
                if recent and _now() - recent < FORCED_LIMIT:
                    return
            entry["due_at"] = _now()
        self._wake.set()

    def start(self) -> None:
        """Run the worker until the process exits (idempotent)."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._thread = threading.Thread(target=self.run, name="model-catalog", daemon=True)
            self._thread.start()

    def run(self, stop: threading.Event | None = None) -> None:
        while True:
            self.refresh_due()
            if stop is not None and stop.is_set():
                return
            self._wake.wait(POLL_SECONDS)
            self._wake.clear()
            if stop is not None and stop.is_set():
                return

    def refresh_due(self) -> bool:
        """Fetch every provider whose list is due.  Returns whether any did.

        A provider waiting for a key is always due: checking costs nothing
        until the key appears, and then its list loads without a restart.
        """
        now = _now()
        with self._lock:
            # A provider is refreshed only by a catalog that holds its fetcher.
            due = [provider_id for provider_id, entry in self._entries.items()
                   if provider_id in self._fetchers and not entry["refreshing"]
                   and (entry["waiting_for_key"] or entry["due_at"] is None or entry["due_at"] <= now)]
            for provider_id in due:
                self._entries[provider_id]["refreshing"] = True
        for provider_id in due:
            self._refresh(provider_id)
        return bool(due)

    # --- internals -------------------------------------------------------

    def _refresh(self, provider_id: str) -> None:
        entry = self._entries[provider_id]
        now = _now()
        failure = None
        try:
            models = self._fetchers[provider_id]()
        except KeyRequired:
            update = {"waiting_for_key": True, "error": None, "failures": 0,
                      "due_at": now + REFRESH_INTERVAL}
        except CatalogError as exc:
            failure = exc
        except Exception:
            # Whatever else a fetcher raises is not safe to show, and must not stop the worker.
            failure = CatalogError("The provider returned an unexpected response.")
        else:
            update = {"models": models, "fetched_at": now, "error": None, "failures": 0,
                      "due_at": now + REFRESH_INTERVAL + timedelta(seconds=random.uniform(0, REFRESH_JITTER.total_seconds())),
                      "waiting_for_key": False}
        if failure is not None:
            failures = entry["failures"] + 1
            delay = min(MIN_RETRY * 2 ** (failures - 1), MAX_RETRY)
            if failure.retry_after and failure.retry_after > delay:
                delay = failure.retry_after
            update = {"error": str(failure), "failures": failures, "due_at": now + delay,
                      "waiting_for_key": False}
        if provider_id in self._configured:
            update["key_configured"] = bool(self._configured[provider_id]())
        with self._lock:
            entry.update(update, last_attempt=now, refreshing=False)
            self._save()

    def _load(self) -> dict[str, dict]:
        entries = {provider_id: _blank() for provider_id in self._fetchers}
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return entries
        saved = data.get("providers") if isinstance(data, dict) else None
        if not isinstance(saved, dict):
            return entries
        for provider_id, saved_entry in saved.items():
            # A reader without fetchers still returns every provider the
            # scanner saved.
            if not isinstance(saved_entry, dict) or (provider_id not in entries
                                                      and provider_id not in providers.PROVIDERS):
                continue
            listed = saved_entry.get("models")
            entries.setdefault(provider_id, _blank()).update(
                models=[model for model in listed if isinstance(model, dict) and isinstance(model.get("id"), str)]
                if isinstance(listed, list) else [],
                fetched_at=_parse(saved_entry.get("fetched_at")),
                due_at=_parse(saved_entry.get("due_at")),
                last_attempt=_parse(saved_entry.get("last_attempt")),
                error=saved_entry.get("error") if isinstance(saved_entry.get("error"), str) else None,
                failures=saved_entry.get("failures") if isinstance(saved_entry.get("failures"), int) else 0,
                waiting_for_key=saved_entry.get("waiting_for_key") is True,
                key_configured=saved_entry.get("key_configured") if isinstance(saved_entry.get("key_configured"), bool) else None,
            )
        return entries

    def _save(self) -> None:
        payload = {"version": 1, "providers": {
            provider_id: {key: (_stamp(value) if isinstance(value, datetime) else value)
                          for key, value in entry.items() if key != "refreshing"}
            for provider_id, entry in self._entries.items()
        }}
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=self._path.name + ".", dir=str(self._path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, indent=2, sort_keys=True)
                fh.write("\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp, 0o644)
            os.replace(tmp, self._path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise


def main() -> int:
    """Refresh due lists once.  The scanner loop calls this every few minutes."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-root", type=Path, required=True, help="project data root (config, runs, state)")
    parser.add_argument("--json", action="store_true", help="print the saved lists instead of refreshing")
    args = parser.parse_args()
    if args.json:
        print(json.dumps(read_snapshot(args.data_root), sort_keys=True))
        return 0
    Catalog(default_path(args.data_root), default_fetchers(), default_configured()).refresh_due()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
