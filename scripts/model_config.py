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
POLICY_FILENAME = "model-policy.json"
DEFAULT_PROVIDER = "openrouter"
DEFAULT_MODEL = f"{DEFAULT_PROVIDER}/deepseek/deepseek-v4.1-flash-1017"
_UNSET = object()


class ModelPolicyError(ValueError):
    """A selected or fallback model is not allowed by the provider policy."""


def default_path(config_path: Path) -> Path:
    return Path(config_path).with_name(FILENAME)


def policy_path(root: Path | str | None = None, config_path: Path | str | None = None) -> Path:
    """Where the allowed-entrypoint and fallback policy lives.

    The policy sits next to ``model.txt`` in the data root.  When a caller
    passes its ``model.txt`` path instead of a data root, use the sibling file
    so the policy cannot leak between two data roots.
    """
    if root is not None:
        return providers.data_root(root) / "config" / POLICY_FILENAME
    if config_path is not None:
        return Path(config_path).with_name(POLICY_FILENAME)
    return providers.data_root() / "config" / POLICY_FILENAME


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
    worker; a target's patch override still wins over it.  Every source is
    resolved through the provider policy, so a disabled entrypoint or a paid
    fallback can never be selected.
    """
    if explicit is not None:
        explicit_values = normalize_chain(explicit)
        if explicit_values:
            check_chain_allowed(explicit_values)
            return resolve_chain(explicit_values)
    sources = (load_chain(patch_model_path(repo)), load_chain(scan_model_path()),
               load_chain(patch_model_path()), os.environ.get('OPENROUTER_MODEL'), DEFAULT_MODEL)
    for source in sources:
        values = normalize_chain(source)
        if not values:
            continue
        try:
            return resolve_chain(values)
        except ModelPolicyError:
            continue
    return resolve_chain([DEFAULT_MODEL])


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


# --- provider policy ------------------------------------------------------

def _default_allowed() -> list[str]:
    return list(providers.PROVIDERS)


def _policy_is_configured(root: Path | str | None = None,
                          config_path: Path | str | None = None) -> bool:
    return policy_path(root, config_path).exists()


def load_policy(root: Path | str | None = None,
                config_path: Path | str | None = None) -> dict:
    """Read the allowed entrypoints and fallback models.

    An absent file preserves the historical all-entrypoint behaviour.  A file
    that exists but is unreadable or malformed fails closed: no entrypoints
    are allowed, so a broken policy cannot silently spend OpenRouter tokens.
    """
    path = policy_path(root, config_path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"allowed_providers": _default_allowed(), "fallback_models": []}
    except (OSError, ValueError, UnicodeError):
        return {"allowed_providers": [], "fallback_models": []}
    if not isinstance(data, dict):
        return {"allowed_providers": [], "fallback_models": []}
    known = list(providers.PROVIDERS)
    raw_allowed = data.get("allowed_providers", known)
    if not isinstance(raw_allowed, list):
        allowed = []
    else:
        requested = {item for item in raw_allowed if isinstance(item, str)}
        allowed = [provider_id for provider_id in known if provider_id in requested]
    raw_fallback = data.get("fallback_models", [])
    try:
        fallback = normalize_chain(raw_fallback)
    except (TypeError, ValueError):
        fallback = []
    fallback = [model for model in fallback
                if providers.split(model)[0] in allowed
                and not providers.is_paid(providers.split(model)[0])]
    return {"allowed_providers": allowed, "fallback_models": fallback}


def describe_policy(root: Path | str | None = None,
                    config_path: Path | str | None = None) -> dict:
    """The policy plus entrypoint metadata the Settings form needs."""
    policy = load_policy(root, config_path)
    statuses = {item["id"]: item for item in providers.status(root)}
    return {
        "allowed_providers": policy["allowed_providers"],
        "fallback_models": policy["fallback_models"],
        "providers": [{
            "id": provider.id,
            "label": provider.label,
            "allowed": provider.id in policy["allowed_providers"],
            "configured": bool(statuses.get(provider.id, {}).get("configured")),
            "subscription": not provider.pay_as_you_go,
            "pay_as_you_go": provider.pay_as_you_go,
        } for provider in providers.PROVIDERS.values()],
    }


def check_chain_allowed(chain, root: Path | str | None = None,
                        config_path: Path | str | None = None) -> list[str]:
    """Raise when a saved chain uses a disabled entrypoint or a paid fallback."""
    values = normalize_chain(chain)
    policy = load_policy(root, config_path)
    allowed = set(policy["allowed_providers"])
    for index, model in enumerate(values):
        provider_id = providers.split(model)[0]
        provider = providers.PROVIDERS.get(provider_id)
        label = provider.label if provider else provider_id
        if provider_id not in allowed:
            raise ModelPolicyError(
                f"{model} uses {label}, which is not an allowed entrypoint. "
                "Choose an allowed entrypoint in Settings → Provider access.")
        if index > 0 and providers.is_paid(provider_id):
            raise ModelPolicyError(
                f"{model} uses {label}, which is pay-as-you-go and cannot be used as a fallback.")
    return values


def save_policy(root: Path | str | None = None,
                allowed_providers=_UNSET, fallback_models=_UNSET,
                config_path: Path | str | None = None) -> dict:
    """Save the allowed entrypoints and subscription-only fallback list."""
    current = load_policy(root, config_path)
    if allowed_providers is _UNSET:
        allowed_raw = current["allowed_providers"]
    else:
        if not isinstance(allowed_providers, (list, tuple)) or isinstance(allowed_providers, str):
            raise ModelPolicyError("Choose the allowed entrypoints as a list.")
        if not all(isinstance(item, str) for item in allowed_providers):
            raise ModelPolicyError("Choose valid allowed entrypoints.")
        known = list(providers.PROVIDERS)
        requested = set(allowed_providers)
        unknown = sorted(requested - set(known))
        if unknown:
            raise ModelPolicyError(f"Unknown entrypoint: {unknown[0]}.")
        allowed_raw = [provider_id for provider_id in known if provider_id in requested]

    if fallback_models is _UNSET:
        fallback_raw = current["fallback_models"]
    else:
        if fallback_models is None:
            fallback_raw = []
        elif isinstance(fallback_models, str) or not isinstance(fallback_models, (list, tuple)):
            raise ModelPolicyError("Choose fallback models as a list.")
        else:
            fallback_raw = normalize_chain(fallback_models)

    allowed_set = set(allowed_raw)
    for model in fallback_raw:
        provider_id = providers.split(model)[0]
        provider = providers.PROVIDERS.get(provider_id)
        label = provider.label if provider else provider_id
        if provider_id not in allowed_set:
            raise ModelPolicyError(
                f"{model} uses {label}, which is not an allowed entrypoint.")
        if providers.is_paid(provider_id):
            raise ModelPolicyError(
                f"{model} uses {label}, which is pay-as-you-go and cannot be used as a fallback.")

    payload = {"allowed_providers": allowed_raw, "fallback_models": fallback_raw}
    path = policy_path(root, config_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        _remove(Path(tmp))
        raise
    return describe_policy(root, config_path)


def resolve_chain(value, root: Path | str | None = None,
                  config_path: Path | str | None = None, *,
                  include_fallback: bool = True,
                  allow_empty: bool = False) -> list[str]:
    """Filter a selected chain and append the policy's fallback models.

    Disabled entrypoints are dropped.  Once a policy file exists, a paid
    entrypoint is never allowed in a fallback position.  Without a policy file
    the older same-entrypoint chain behaviour is preserved.
    """
    values = normalize_chain(value)
    if not values:
        values = [DEFAULT_MODEL]
    policy = load_policy(root, config_path)
    strict = _policy_is_configured(root, config_path)
    allowed = set(policy["allowed_providers"])
    primary_provider = providers.split(values[0])[0]
    result: list[str] = []
    for index, model in enumerate(values):
        provider_id = providers.split(model)[0]
        if provider_id not in allowed:
            continue
        if index > 0 and providers.is_paid(provider_id):
            if strict or provider_id != primary_provider:
                continue
        if model not in result:
            result.append(model)
    if include_fallback:
        for model in policy["fallback_models"]:
            provider_id = providers.split(model)[0]
            if provider_id not in allowed or providers.is_paid(provider_id):
                continue
            if model not in result:
                result.append(model)
    if not result and not allow_empty:
        raise ModelPolicyError(
            "No allowed provider/model is configured. Choose an allowed entrypoint "
            "or add a fallback model in Settings → Provider access.")
    return result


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


def effective_chain(value, root: Path | str | None = None,
                    config_path: Path | str | None = None) -> list[str]:
    """The models OpenCode should try under the provider policy."""
    return resolve_chain(value, root=root, config_path=config_path)


def effective(value: str, root: Path | str | None = None,
              config_path: Path | str | None = None) -> str:
    """The first model OpenCode should run: the value, or the default."""
    return effective_chain(value, root=root, config_path=config_path)[0]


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


def save(path: Path, value, root: Path | str | None = None,
         config_path: Path | str | None = None) -> dict:
    path = Path(path)
    if config_path is None and root is None and path.name == FILENAME:
        config_path = path
    normalized = normalize_chain(value)
    if normalized:
        normalized = check_chain_allowed(normalized, root=root, config_path=config_path)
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
    show_chain = sub.add_parser("show-chain", help="effective models, one per line")
    show_chain.add_argument("--fallback", action="store_true", help="include configured fallback models (the default)")
    sub.add_parser("json", help="normalized status")
    sub.add_parser("allowed-providers", help="allowed entrypoint ids, one per line")
    resolver = sub.add_parser("resolve", help="resolve an explicit chain under the provider policy")
    resolver.add_argument("model", nargs="*")
    setter = sub.add_parser("set", help="set one or more provider/model values")
    setter.add_argument("model", nargs="+")
    sub.add_parser("reset", help="use the default")
    args = parser.parse_args()

    path = Path(args.config)
    if args.cmd == "show":
        try:
            chain = resolve_chain(describe(path)["models"], config_path=path, allow_empty=True)
        except ValueError:
            chain = []
        print(chain[0] if chain else "")
    elif args.cmd == "show-chain":
        try:
            chain = resolve_chain(describe(path)["models"], config_path=path, allow_empty=True)
        except ValueError:
            chain = []
        print("\n".join(chain))
    elif args.cmd == "json":
        print(json.dumps(describe(path), sort_keys=True))
    elif args.cmd == "allowed-providers":
        print("\n".join(load_policy(config_path=path)["allowed_providers"]))
    elif args.cmd == "resolve":
        try:
            chain = resolve_chain(args.model, config_path=path, allow_empty=True)
        except ValueError:
            chain = []
        print("\n".join(chain))
    elif args.cmd == "set":
        print(json.dumps(save(path, args.model), sort_keys=True))
    elif args.cmd == "reset":
        clear(path)
        print(json.dumps(describe(path), sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
