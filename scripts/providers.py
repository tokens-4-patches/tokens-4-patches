#!/usr/bin/env python3
"""Model providers the scanner and the patch worker can run on.

A model is stored as ``<provider id>/<model id>``, which is exactly the string
OpenCode expects: ``openrouter/deepseek/deepseek-v4.1-flash-1017`` or
``zai-coding-plan/glm-5.4``.

Each provider has one API key, read from the worker's environment (the worker
half of ``~/.config/tokens-4-patches/.env``).  ``secret_env`` is the name this
project documents; ``key_env`` is the name OpenCode reads, so the shell and
Python entry points bridge the two for ``zai-coding-plan``.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass

MAX_MODEL_LEN = 200
_CHAR = r"[A-Za-z0-9._~+@-]"
# An OpenRouter id is always ``author/model``; a variant suffix such as
# ``:free`` or ``:batch`` belongs to the model.
OPENROUTER_MODEL = re.compile(rf"^{_CHAR}+/{_CHAR}+(?::{_CHAR}+)*$")
# Z.AI ids are plain names such as ``glm-5.4``.  Stay permissive so a new id
# can be typed before the catalog knows it.
GENERAL_MODEL = re.compile(r"^[A-Za-z0-9._~:/+@-]+$")


@dataclass(frozen=True)
class Provider:
    id: str
    label: str
    secret_env: str
    key_env: str
    # Model ids that make sense after the ``<provider id>/`` prefix.
    model_pattern: re.Pattern


PROVIDERS: dict[str, Provider] = {
    "openrouter": Provider(
        id="openrouter",
        label="OpenRouter",
        secret_env="OPENROUTER_API_KEY",
        key_env="OPENROUTER_API_KEY",
        model_pattern=OPENROUTER_MODEL,
    ),
    "zai-coding-plan": Provider(
        id="zai-coding-plan",
        label="Z.AI Coding Plan",
        secret_env="ZAI_API_KEY",
        key_env="ZHIPU_API_KEY",
        model_pattern=GENERAL_MODEL,
    ),
}


def split(model: str) -> tuple[str, str]:
    """Split ``provider/model`` at the first slash."""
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
    """The provider id of a ``provider/model`` string ('' when unrecognised)."""
    provider_id, model_id = split(model)
    return provider_id if valid_model(provider_id, model_id) else ""


def key(provider: Provider) -> str:
    """The provider's key from the environment, under either of its names."""
    return (os.environ.get(provider.secret_env, "").strip()
            or os.environ.get(provider.key_env, "").strip())


def configured(provider: Provider) -> bool:
    return bool(key(provider))


def status() -> list[dict]:
    """Which providers have a key.  Never returns a key itself."""
    return [{"id": provider.id, "label": provider.label, "env": provider.secret_env,
             "configured": configured(provider)} for provider in PROVIDERS.values()]
