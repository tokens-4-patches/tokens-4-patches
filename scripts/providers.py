#!/usr/bin/env python3
"""Model entrypoints the scanner and the patch worker can run on.

A model is stored as ``<entrypoint id>/<model id>``, which is exactly the
string OpenCode expects: ``openrouter/deepseek/deepseek-v4.1-flash-1017``,
``zai-coding-plan/glm-5.4`` or ``opencode-go/deepseek-v4.1-flash``.

An entrypoint is the outermost account or subscription that serves a model:
OpenRouter, the Z.AI Coding Plan or OpenCode Go.  The word "provider" is left
for what OpenRouter calls its upstream model authors.

Each entrypoint has one API key.  The shell's environment (the worker half of
``~/.config/tokens-4-patches/.env``) wins; a key saved through the dashboard is
kept in the findings SQLite database in a ``provider_credentials`` table.  The
database is part of the same data root as the rest of the app state and has the
same 0600 permissions.  ``key_env`` is the name OpenCode reads, so the shell and
Python entry points bridge the two names for ``zai-coding-plan``.
"""
from __future__ import annotations

import argparse
import os
import re
import shlex
import sqlite3
from dataclasses import dataclass
from pathlib import Path

MAX_MODEL_LEN = 200
_CHAR = r"[A-Za-z0-9._~+@-]"
# An OpenRouter id is always ``author/model``; a variant suffix such as
# ``:free`` or ``:batch`` belongs to the model.
OPENROUTER_MODEL = re.compile(rf"^{_CHAR}+/{_CHAR}+(?::{_CHAR}+)*$")
# Z.AI and OpenCode Go ids are plain names such as ``glm-5.4``.  Stay
# permissive so a new id can be typed before the catalog knows it.
GENERAL_MODEL = re.compile(r"^[A-Za-z0-9._~:/+@-]+$")


@dataclass(frozen=True)
class Entrypoint:
    id: str
    label: str
    secret_env: str
    key_env: str
    # Model ids that make sense after the ``<entrypoint id>/`` prefix.
    model_pattern: re.Pattern


# Kept as an alias so older imports keep working while the UI says entrypoint.
Provider = Entrypoint


PROVIDERS: dict[str, Entrypoint] = {
    "openrouter": Entrypoint(
        id="openrouter",
        label="OpenRouter",
        secret_env="OPENROUTER_API_KEY",
        key_env="OPENROUTER_API_KEY",
        model_pattern=OPENROUTER_MODEL,
    ),
    "zai-coding-plan": Entrypoint(
        id="zai-coding-plan",
        label="Z.AI Coding Plan",
        secret_env="ZAI_API_KEY",
        key_env="ZHIPU_API_KEY",
        model_pattern=GENERAL_MODEL,
    ),
    "opencode-go": Entrypoint(
        id="opencode-go",
        label="OpenCode Go",
        secret_env="OPENCODE_API_KEY",
        key_env="OPENCODE_API_KEY",
        model_pattern=GENERAL_MODEL,
    ),
}
ENTRYPOINTS = PROVIDERS


def split(model: str) -> tuple[str, str]:
    """Split ``entrypoint/model`` at the first slash."""
    provider_id, _, model_id = (model or "").partition("/")
    return provider_id, model_id


def valid_model(provider_id: str, model_id: str) -> bool:
    """Whether ``model_id`` can follow ``provider_id/``."""
    provider = PROVIDERS.get(provider_id)
    if not provider or not model_id or len(model_id) > MAX_MODEL_LEN:
        return False
    if "://" in model_id or "//" in model_id:
        return False
    return provider.model_pattern.fullmatch(model_id) is not None


def provider_of(model: str) -> str:
    """The entrypoint id of a ``entrypoint/model`` string ('' when unrecognised)."""
    provider_id, model_id = split(model)
    return provider_id if valid_model(provider_id, model_id) else ""


# --- storage ---------------------------------------------------------------

CREDENTIALS_TABLE = "provider_credentials"
BILLING_TABLE = "entrypoint_billing"


def config_dir() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "tokens-4-patches"


def data_root(explicit: Path | str | None = None) -> Path:
    """Where the app keeps its state.  Mirrors the shell's ROOT/T4P_DATA_ROOT."""
    if explicit is not None:
        return Path(explicit)
    configured = os.environ.get("T4P_DATA_ROOT") or os.environ.get("T4P_STATE_DIR")
    if configured:
        return Path(configured)
    base = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state"))
    return base / "tokens-4-patches"


def database_path(root: Path | str | None = None) -> Path:
    return data_root(root) / "state" / "findings.sqlite3"


def _connect(root: Path | str | None, *, create: bool) -> sqlite3.Connection | None:
    path = database_path(root)
    if not create and not path.exists():
        return None
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    db = sqlite3.connect(path, timeout=5)
    db.execute("PRAGMA busy_timeout=5000")
    if create:
        db.execute(f"""
            CREATE TABLE IF NOT EXISTS {CREDENTIALS_TABLE} (
                provider_id TEXT PRIMARY KEY,
                secret TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        """)
        db.execute(f"""
            CREATE TABLE IF NOT EXISTS {BILLING_TABLE} (
                provider_id TEXT PRIMARY KEY,
                monthly_price_usd REAL,
                monthly_tokens INTEGER,
                updated_at TEXT NOT NULL
            )
        """)
        db.commit()
    return db


def saved_key(provider: Entrypoint, root: Path | str | None = None) -> str:
    db = _connect(root, create=False)
    if db is None:
        return ""
    try:
        row = db.execute(
            f"SELECT secret FROM {CREDENTIALS_TABLE} WHERE provider_id = ?", (provider.id,)
        ).fetchone()
    except sqlite3.Error:
        return ""
    finally:
        db.close()
    return row[0].strip() if row and isinstance(row[0], str) else ""


def _env_file_value(name: str) -> str:
    """Read one assignment from the operator's .env without executing it.

    The review service deliberately does not load provider keys into its own
    process, but it still has to tell the dashboard whether a key comes from
    the environment.  This parser only handles simple NAME=value lines.
    """
    path = config_dir() / ".env"
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return ""
    for line in lines:
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        if text.startswith("export "):
            text = text[len("export "):].strip()
        key, sep, value = text.partition("=")
        if sep and key.strip() == name:
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                value = value[1:-1]
            return value.strip()
    return ""


def environment_key(provider: Entrypoint) -> str:
    """The key from the process environment.

    The shell entry points load the operator's .env before they run, so this is
    the whole environment story for workers.  The dashboard, which deliberately
    does not import those keys, uses ``env_file_key`` only to label the source.
    """
    return (os.environ.get(provider.secret_env, "").strip()
            or os.environ.get(provider.key_env, "").strip())


def env_file_key(provider: Entrypoint) -> str:
    """The key's assignment in the operator's .env, if any."""
    return (_env_file_value(provider.secret_env)
            or _env_file_value(provider.key_env))


def key(provider: Entrypoint, root: Path | str | None = None) -> str:
    """The provider's key: environment first, then the dashboard's saved key."""
    return environment_key(provider) or saved_key(provider, root)


def configured(provider: Entrypoint, root: Path | str | None = None) -> bool:
    return bool(key(provider, root))


def source(provider: Entrypoint, root: Path | str | None = None) -> str:
    """Where the effective key comes from, without returning it."""
    if environment_key(provider) or env_file_key(provider):
        return "environment"
    if saved_key(provider, root):
        return "database"
    return "missing"


def preview(secret: str) -> str:
    """Mask a saved key; the dashboard only ever receives this form."""
    value = (secret or "").strip()
    suffix = value[-4:] if len(value) >= 16 and all("!" <= ch <= "~" for ch in value) else ""
    return "••••" + suffix


def status(root: Path | str | None = None) -> list[dict]:
    """Which entrypoints have a key and where it comes from.  Never a key."""
    result = []
    for provider in PROVIDERS.values():
        saved = saved_key(provider, root)
        origin = "environment" if environment_key(provider) or env_file_key(provider) else "database" if saved else "missing"
        result.append({
            "id": provider.id,
            "label": provider.label,
            "env": provider.secret_env,
            "source": origin,
            "configured": origin != "missing",
            "preview": preview(saved) if origin == "database" else None,
        })
    return result


def _validate_secret(value) -> str:
    if not isinstance(value, str):
        raise ValueError("The key must be text.")
    value = value.strip()
    if not 8 <= len(value) <= 512:
        raise ValueError("Enter an API key of 8 to 512 characters.")
    if not all("!" <= char <= "~" for char in value):
        raise ValueError("The key contains whitespace or control characters.")
    return value


def store(root: Path | str | None, provider_id: str, secret) -> None:
    """Save or remove one entrypoint key in the findings database."""
    provider = PROVIDERS.get(provider_id)
    if provider is None:
        raise ValueError("Unknown entrypoint.")
    db = _connect(root, create=True)
    assert db is not None
    try:
        if secret is None or (isinstance(secret, str) and not secret.strip()):
            db.execute(f"DELETE FROM {CREDENTIALS_TABLE} WHERE provider_id = ?", (provider.id,))
        else:
            value = _validate_secret(secret)
            from datetime import datetime, timezone
            stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
            db.execute(
                f"INSERT INTO {CREDENTIALS_TABLE} (provider_id, secret, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(provider_id) DO UPDATE SET secret = excluded.secret, updated_at = excluded.updated_at",
                (provider.id, value, stamp),
            )
        db.commit()
    finally:
        db.close()


def billing(root: Path | str | None = None) -> dict[str, dict]:
    """Rough subscription cost inputs per entrypoint, for spend estimates."""
    db = _connect(root, create=False)
    if db is None:
        return {}
    try:
        rows = db.execute(
            f"SELECT provider_id, monthly_price_usd, monthly_tokens FROM {BILLING_TABLE}"
        ).fetchall()
    except sqlite3.Error:
        return {}
    finally:
        db.close()
    result = {}
    for provider_id, price, tokens in rows:
        if provider_id not in PROVIDERS:
            continue
        if isinstance(price, bool) or not isinstance(price, (int, float)):
            continue
        if isinstance(tokens, bool) or not isinstance(tokens, int) or tokens <= 0:
            continue
        result[provider_id] = {"monthly_price_usd": float(price), "monthly_tokens": tokens}
    return result


def store_billing(root: Path | str | None, provider_id: str,
                  monthly_price_usd, monthly_tokens) -> None:
    """Set the two numbers behind a subscription's dollar-per-token estimate."""
    provider = PROVIDERS.get(provider_id)
    if provider is None:
        raise ValueError("Unknown entrypoint.")
    if provider_id == "openrouter":
        raise ValueError("OpenRouter is pay-per-use; it records its own cost.")
    empty = monthly_price_usd is None and monthly_tokens is None
    if empty:
        db = _connect(root, create=True)
        assert db is not None
        try:
            db.execute(f"DELETE FROM {BILLING_TABLE} WHERE provider_id = ?", (provider_id,))
            db.commit()
        finally:
            db.close()
        return
    try:
        price = float(monthly_price_usd)
        tokens = int(monthly_tokens)
    except (TypeError, ValueError):
        raise ValueError("Enter a monthly price and token allowance.") from None
    if not (0 <= price <= 100000) or not (0 < tokens <= 10 ** 15):
        raise ValueError("Enter a monthly price and token allowance.")
    db = _connect(root, create=True)
    assert db is not None
    try:
        from datetime import datetime, timezone
        stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
        db.execute(
            f"INSERT INTO {BILLING_TABLE} (provider_id, monthly_price_usd, monthly_tokens, updated_at) "
            "VALUES (?, ?, ?, ?) ON CONFLICT(provider_id) DO UPDATE SET "
            "monthly_price_usd = excluded.monthly_price_usd, "
            "monthly_tokens = excluded.monthly_tokens, updated_at = excluded.updated_at",
            (provider_id, price, tokens, stamp),
        )
        db.commit()
    finally:
        db.close()


def shell_exports(root: Path | str | None = None) -> str:
    """Exports for the scanner shell.  Environment values are never overridden."""
    lines = []
    for provider in PROVIDERS.values():
        if os.environ.get(provider.key_env, "").strip():
            continue
        saved = saved_key(provider, root)
        if saved:
            lines.append(f"export {provider.key_env}={shlex.quote(saved)}")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-root", type=Path)
    parser.add_argument("--sh", action="store_true", help="print shell exports for saved keys")
    parser.add_argument("--json", action="store_true", help="print entrypoint key status")
    args = parser.parse_args()
    if args.sh:
        print(shell_exports(args.data_root))
    elif args.json:
        import json
        print(json.dumps(status(args.data_root), indent=2, sort_keys=True))
    else:
        parser.error("choose --sh or --json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
