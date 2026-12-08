#!/usr/bin/env python3
"""Read/write saved models.

A saved model is ``provider/model id``, which is exactly the string OpenCode
expects: ``openrouter/deepseek/deepseek-v4.1-flash-1017`` or
``zai-coding-plan/glm-5.4``.  A missing or empty file means the default.

The scanner's default model lives in ``config/model.txt`` next to
``repos.txt``.  Older versions stored a bare OpenRouter slug in
``config/openrouter.model``; that file is read while ``model.txt`` is absent
and removed on the first save, so the two can never disagree.
"""
from __future__ import annotations

import argparse
import json
import os
import tempfile
from pathlib import Path
from urllib.parse import quote

import providers

FILENAME = "model.txt"
LEGACY_FILENAME = "openrouter.model"
DEFAULT_PROVIDER = "openrouter"
DEFAULT_MODEL = f"{DEFAULT_PROVIDER}/deepseek/deepseek-v4.1-flash-1017"


def default_path(config_path: Path) -> Path:
    return Path(config_path).with_name(FILENAME)


def scan_model_path(root: Path | str | None = None) -> Path:
    """The shared default chain used by scanner phases and the patch worker."""
    return providers.data_root(root) / "config" / FILENAME


def patch_model_path(repo: str | None = None) -> Path:
    root = Path(os.environ.get('XDG_CONFIG_HOME', Path.home() / '.config')) / 'tokens-4-patches/patch-models'
    if repo is None:
        return root / 'default.model'
    return root / 'projects' / (quote(repo.casefold(), safe='') + '.model')


def patch_models(repo: str, explicit: str | list[str] | None = None) -> list[str]:
    """The ordered models for a patch job, from every saved source.

    The dashboard's default model chain is shared by the scanner and the patch
    worker; a target's patch override still wins over it.
    """
    sources = (explicit, load_chain(patch_model_path(repo)), load_chain(scan_model_path()),
               load_chain(patch_model_path()), os.environ.get('OPENROUTER_MODEL'), DEFAULT_MODEL)
    for source in sources:
        values = normalize_chain(source)
        if values:
            return values
    return [DEFAULT_MODEL]


def patch_model(repo: str, explicit: str | None) -> str:
    """The first model a patch job tries, for callers that need one."""
    return patch_models(repo, explicit)[0]


def normalize(value: str) -> str:
    """Return ``provider/model``, upgrading bare OpenRouter slugs."""
    value = (value or "").strip()
    if not value:
        return ""
    provider_id, model_id = providers.split(value)
    if providers.valid_model(provider_id, model_id):
        return f"{provider_id}/{model_id}"
    # Anything else is a bare OpenRouter slug, as older versions stored it
    # (``openrouter/auto`` is one such slug, not a provider prefix).
    if providers.valid_model(DEFAULT_PROVIDER, value):
        return f"{DEFAULT_PROVIDER}/{value}"
    raise ValueError("expected provider/model, for example openrouter/author/model or zai-coding-plan/glm-5.4")


def normalize_chain(value) -> list[str]:
    """Normalize one model or an ordered list of models, dropping duplicates."""
    if value is None:
        return []
    if isinstance(value, str):
        parts = [value]
    elif isinstance(value, (list, tuple)):
        parts = list(value)
    else:
        raise ValueError("expected a model or a list of models")
    result: list[str] = []
    for part in parts:
        if not isinstance(part, str):
            raise ValueError("expected a model or a list of models")
        # A newline-separated value is what one of the on-disk files contains.
        for line in part.splitlines():
            line = line.strip()
            if not line:
                continue
            normalized = normalize(line)
            if normalized and normalized not in result:
                result.append(normalized)
    return result


def parse(value: str) -> tuple[str, str]:
    """Split a normalized model into ``(provider id, model id)``."""
    return providers.split(normalize(value))


def _remove(path: Path) -> bool:
    try:
        Path(path).unlink()
    except OSError:
        return False
    return True


def load_chain(path: Path) -> list[str]:
    """The ordered models saved in ``path``, or [] when the default applies.

    The file holds one model per line.  A file written by an older version has
    a single line, which is simply a one-model chain.
    """
    for candidate in (path, Path(path).with_name(LEGACY_FILENAME)):
        try:
            text = Path(candidate).read_text(encoding="utf-8")
        except OSError:
            continue
        try:
            return normalize_chain(text)
        except ValueError:
            return []
    return []


def load(path: Path) -> str:
    """The first saved model, or '' when the default applies."""
    values = load_chain(path)
    return values[0] if values else ""


def effective_chain(value) -> list[str]:
    """The models OpenCode should try: the value, or the built-in default."""
    values = normalize_chain(value)
    return values or [DEFAULT_MODEL]


def effective(value: str) -> str:
    """The first model OpenCode should run: the value, or the default."""
    return effective_chain(value)[0]


def describe(path: Path) -> dict:
    saved = load_chain(path)
    models = saved or [DEFAULT_MODEL]
    return {
        "model": models[0],
        "models": models,
        "configured": bool(saved),
        "default": DEFAULT_MODEL,
        "provider": providers.provider_of(models[0]),
    }


def clear(path: Path) -> bool:
    removed = _remove(path)
    _remove(Path(path).with_name(LEGACY_FILENAME))
    return removed


def save(path: Path, value) -> dict:
    normalized = normalize_chain(value)
    path = Path(path)
    if not normalized:
        clear(path)
        return describe(path)

    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write("\n".join(normalized) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        _remove(Path(tmp))
        raise
    _remove(path.with_name(LEGACY_FILENAME))
    return describe(path)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default=f"config/{FILENAME}")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("show", help="first effective model")
    sub.add_parser("show-chain", help="effective models, one per line")
    sub.add_parser("json", help="normalized status")
    setter = sub.add_parser("set", help="set one or more provider/model values")
    setter.add_argument("model", nargs="+")
    sub.add_parser("reset", help="use the default")
    args = parser.parse_args()

    path = Path(args.config)
    if args.cmd == "show":
        print(describe(path)["model"])
    elif args.cmd == "show-chain":
        print("\n".join(describe(path)["models"]))
    elif args.cmd == "json":
        print(json.dumps(describe(path), sort_keys=True))
    elif args.cmd == "set":
        print(json.dumps(save(path, args.model), sort_keys=True))
    elif args.cmd == "reset":
        clear(path)
        print(json.dumps(describe(path), sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
