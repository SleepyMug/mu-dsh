"""The models of the ``[codex]`` route, from the installed dsh's own Codex catalog.

Every user's dsh reaches the shared ChatGPT sign-in as a plain
``openai-responses`` route on the relay (see gateway/src/codex.ts), so their
dsh does not know these are Codex models: each model is listed in full,
including the thinking levels it offers and what each sends on the wire.
Those come from pi-ai's catalog, the one dsh's own ``openai-codex`` route
uses, so effort reaches the Codex backend as it would from that route.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Sequence
from pathlib import Path

from control.config import CodexConfig

SCRIPT = Path(__file__).with_name("codexcatalog.mjs")

# pi-ai's thinking levels, lowest first.
LEVELS = ("off", "minimal", "low", "medium", "high", "xhigh", "max")
# Levels pi-ai offers only when the model's map names them.
_OPT_IN = ("xhigh", "max")


class CodexCatalogError(Exception):
    pass


def efforts(model: dict) -> dict | bool:
    """A catalog model's thinking levels, as a dsh ``reasoningEfforts``.

    pi-ai reads a model's ``thinkingLevelMap`` with defaults: a level mapped
    to null is not offered; a base level left out is offered under its own
    name; xhigh and max are offered only when mapped; and ``off`` left out
    sends effort ``none``. dsh's ``reasoningEfforts`` has no defaults (a level
    left out is not offered), so each is spelled out here.
    """
    if not model.get("reasoning"):
        return False
    mapping = model.get("thinkingLevelMap") or {}
    result = {}
    for level in LEVELS:
        if level in mapping:
            if mapping[level] is not None:
                result[level] = mapping[level]
        elif level == "off":
            result[level] = "none"
        elif level not in _OPT_IN:
            result[level] = level
    return result


def entry(model: dict) -> dict:
    """A catalog model as a dsh model entry of a declared route."""
    return {
        "id": model["id"],
        "name": model.get("name") or model["id"],
        "contextWindow": model["contextWindow"],
        "maxTokens": model["maxTokens"],
        "input": model.get("input") or ["text"],
        "reasoningEfforts": efforts(model),
    }


def resolve(codex: CodexConfig, catalog: list[dict]) -> list[dict]:
    """The route's models: the whole catalog, or ``[[codex.models]]`` over it.

    A listed model takes what it does not set from the catalog model of the
    same id; one the catalog lacks must set everything dsh needs.
    """
    by_id = {m["id"]: m for m in catalog}
    if not codex.models:
        models = [entry(m) for m in catalog]
    else:
        models = []
        for configured in codex.models:
            base = by_id.get(configured["id"])
            if base is None:
                missing = [k for k in ("contextWindow", "maxTokens", "reasoningEfforts") if k not in configured]
                if missing:
                    raise CodexCatalogError(
                        f"codex.models: {configured['id']!r} is not in the installed dsh's Codex catalog "
                        f"({', '.join(sorted(by_id)) or 'empty'}), so it must set context_window, max_tokens "
                        "and reasoning_efforts"
                    )
                models.append({"name": configured["id"], "input": ["text"], **configured})
            else:
                models.append({**entry(base), **configured})
    if not models:
        raise CodexCatalogError("the installed dsh's Codex catalog has no chat models; list them in [[codex.models]]")
    if codex.default_model and codex.default_model not in [m["id"] for m in models]:
        raise CodexCatalogError(
            f"codex.default_model {codex.default_model!r} is not a Codex model ({', '.join(m['id'] for m in models)})"
        )
    return models


def image_model(route: Sequence[str], catalog: list[dict]) -> str | None:
    """The model that draws images (gateway/src/images.ts): the cheapest of the
    ``route``'s models by the catalog's input price, since all it does is call
    the image tool; models the catalog does not price come last, in order."""
    prices = {m["id"]: m["cost"] for m in catalog if isinstance(m.get("cost"), (int, float))}
    ranked = sorted(enumerate(route), key=lambda pair: (pair[1] not in prices, prices.get(pair[1], 0), pair[0]))
    return ranked[0][1] if ranked else None


class CodexCatalog:
    """Reads the catalog with the dsh install's Node, once per install."""

    def __init__(self, script: Path = SCRIPT):
        self.script = script
        self._cache: dict[Path, list[dict]] = {}

    def models(self, codex: CodexConfig, dsh_package: Path, node: str) -> list[dict]:
        return resolve(codex, self.read(dsh_package, node))

    def read(self, dsh_package: Path, node: str) -> list[dict]:
        if dsh_package not in self._cache:
            try:
                out = subprocess.run(
                    [node, str(self.script), str(dsh_package / "package.json")],
                    capture_output=True, text=True, check=True, timeout=60,
                ).stdout
                models = json.loads(out)["models"]
            except subprocess.CalledProcessError as e:
                lines = e.stderr.strip().splitlines()
                detail = next((line for line in reversed(lines) if "Error" in line), lines[-1] if lines else "")
                raise CodexCatalogError(f"cannot read the Codex catalog of {dsh_package}: {detail}") from None
            except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError) as e:
                raise CodexCatalogError(f"cannot read the Codex catalog of {dsh_package}: {e}") from None
            self._cache[dsh_package] = models
        return self._cache[dsh_package]
