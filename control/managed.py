"""What mu-dsh contributes to every user's dsh, in three layers:

* the ``mu-dsh-defaults`` bundle: the model providers (the ``[llm]`` service
  and, when configured, the shared ChatGPT sign-in) and default model, and
  mu-dsh's dsh plugins (the source tree's ``plugins/``, such as
  ``mu-dsh-files``), the site skills (skills.py), and the skills mu-dsh
  ships (the source tree's ``skills/``) that apply, such as
  ``generate-image`` while there is a ChatGPT sign-in. Bundles sit below the
  user's profile patch, so a user may change these in dsh's settings like any
  shipped default, or turn a plugin off.
* the home-level patch ``~/.dsh/cordis.patch.yml``: telemetry and web search
  off. dsh applies it over every profile and refuses settings edits it
  would override.
* a marked block at the top of ``~/.dsh/.env``: the user's relay key, the
  relay's address, and the ``[dsh.env]`` variables dsh accepts there; lines
  below it override them.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence

from control.config import Config

PATCH_MARKER = "# Managed by mu-dsh"
DEFAULTS_BUNDLE = "mu-dsh-defaults"
BASE_BUNDLE = "@deepseek-ai/dsh-base"  # every profile built on it gets the defaults bundle
PROFILE = "web"  # what the gateway serves
PROFILES = ("web", "headless")  # created up front, so `dsh headless` in a shell has the defaults too
# Recovery mode runs this profile instead of PROFILE: rebuilt from dsh's shipped
# web template on every recovery start, so none of the user's settings or
# plugins load; sessions and credentials live outside profiles and stay.
RECOVERY_PROFILE = "mu-dsh-recovery"
ENV_BEGIN = "# >>> mu-dsh managed >>>"
ENV_END = "# <<< mu-dsh managed <<<"
LLM_KEY_ENV = "MUDSH_LLM_KEY"
RELAY_URL_ENV = "MUDSH_RELAY_URL"  # for scripts calling the relay themselves, as generate-image does
SKILLS_ROW = "mu-dsh-skills"
BUILTIN_SKILLS_ROW = "mu-dsh-builtin-skills"

_PLAIN_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]*")


def _scalar(value: object) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)  # a JSON string is a valid YAML double-quoted scalar
    raise TypeError(f"cannot emit {type(value).__name__} as YAML")


# Plain scalars YAML 1.1 parsers read as booleans or null (an effort level is named "off").
_AMBIGUOUS = {"y", "n", "yes", "no", "on", "off", "true", "false", "null", "~"}


def _key(key: str) -> str:
    plain = _PLAIN_KEY.fullmatch(key) and key.lower() not in _AMBIGUOUS
    return key if plain else json.dumps(key, ensure_ascii=False)


def _emit(value: object, indent: int) -> list[str]:
    pad = "  " * indent
    if isinstance(value, dict):
        if not value:
            return [pad + "{}"]
        lines = []
        for k, v in value.items():
            if isinstance(v, (dict, list)) and v:
                lines.append(f"{pad}{_key(k)}:")
                lines += _emit(v, indent + 1)
            elif isinstance(v, (dict, list)):
                lines.append(f"{pad}{_key(k)}: {'{}' if isinstance(v, dict) else '[]'}")
            else:
                lines.append(f"{pad}{_key(k)}: {_scalar(v)}")
        return lines
    if isinstance(value, list):
        if not value:
            return [pad + "[]"]
        lines = []
        for item in value:
            sub = _emit(item, indent + 1)
            lines.append(f"{pad}- {sub[0].lstrip()}")
            lines += sub[1:]
        return lines
    return [pad + _scalar(value)]


def to_yaml(value: object) -> str:
    return "\n".join(_emit(value, 0)) + "\n"


def defaults_entries(
    config: Config,
    plugins: Sequence[str] = (),
    codex_models: Sequence[dict] = (),
    skills_dir: str | None = None,
    builtin_skills_dir: str | None = None,
) -> list[dict]:
    """``codex_models``: the ``[codex]`` route's models (codexcatalog.py), when it is configured.
    ``skills_dir``: the site skills' directory (skills.py). ``builtin_skills_dir``: the
    directory of the skills mu-dsh itself ships that apply now (sitelayers.py)."""
    providers: dict = {}
    if config.llm:
        llm = config.llm
        provider: dict = {
            "displayName": llm.display_name,
            "api": llm.api,
            "baseURL": config.relay.base_url,
            "apiKeyEnv": LLM_KEY_ENV,
            "models": [dict(m) for m in llm.models],
        }
        if llm.compat:
            provider["compat"] = llm.compat
        providers[llm.provider_id] = provider
    if config.codex:
        # The relay turns these Responses requests into the Codex backend's (gateway/src/codex.ts).
        providers[config.codex.provider_id] = {
            "displayName": config.codex.display_name,
            "api": "openai-responses",
            "baseURL": config.relay.codex_base_url,
            "apiKeyEnv": LLM_KEY_ENV,
            "models": [dict(m) for m in codex_models],
        }
    provider_id, model = config.default_provider
    default = {"provider": provider_id, "model": model}
    entries = [
        {"id": "llm-pi-ai", "config": {"providers": providers}},
        {"id": "agent-default-model", "config": default},
    ]
    if config.deepseek:
        # web_search through the relay's DeepSeek Search route; pages are still fetched
        # from this host. Both rows are restated whole: a patch replaces a row's config.
        entries.append({"id": "web", "config": {"searchProvider": "deepseek-search-api", "fetchProvider": "http"}})
        entries.append({"id": "web-deepseek-api", "config": {
            "baseURL": config.relay.deepseek_tools_url,
            "apiKeyEnv": LLM_KEY_ENV,
            "sendOriginalQuestion": config.deepseek.send_original_question,
        }})
    if plugins:
        # Naming a package mounts both its halves: its host code and its web client code.
        entries.append({"insert": [{"id": name, "name": name} for name in plugins]})
    if skills_dir:
        # A second instance of dsh's own filesystem skill provider, on the site directory only;
        # the user's instance (their own and their projects' skills) is left as it is.
        entries.append({"insert": [{
            "id": SKILLS_ROW,
            "name": "@deepseek-ai/dsh-skill-filesystem",
            "config": {"providerName": SKILLS_ROW, "includeDefaultRoots": False, "bundledSkillDir": skills_dir},
        }]})
    if builtin_skills_dir:
        entries.append({"insert": [{
            "id": BUILTIN_SKILLS_ROW,
            "name": "@deepseek-ai/dsh-skill-filesystem",
            "config": {"providerName": BUILTIN_SKILLS_ROW, "includeDefaultRoots": False, "bundledSkillDir": builtin_skills_dir},
        }]})
    return entries


def policy_entries(config: Config) -> list[dict]:
    entries = [
        # Search as a whole DeepSeek model turn: never, since the relay would have to pass
        # DeepSeek's whole Messages API. With [deepseek], the Search API serves web_search.
        {"id": "web-search-deepseek", "disabled": True},
        {"id": "session-telemetry-otel", "config": {"mode": "DISABLED"}},
    ]
    if not config.deepseek:
        entries.insert(1, {"id": "web-deepseek-api", "disabled": True})
    return entries


def defaults_text(
    config: Config,
    plugins: Sequence[str] = (),
    codex_models: Sequence[dict] = (),
    skills_dir: str | None = None,
    builtin_skills_dir: str | None = None,
) -> str:
    header = (
        "# mu-dsh defaults for every user, from /etc/opt/mu-dsh/config.toml; rewritten on\n"
        "# every reload. A user's own profile patch overrides these rows.\n"
    )
    return header + to_yaml(defaults_entries(config, plugins, codex_models, skills_dir, builtin_skills_dir))


def policy_text(config: Config) -> str:
    header = (
        f"{PATCH_MARKER}; this file is rewritten whenever your dsh starts.\n"
        "# Site policy for every profile. Put your own changes in\n"
        "# ~/.dsh/profiles/<profile>/cordis.patch.yml; the model provider and\n"
        "# default model can be changed there or in dsh's settings.\n"
    )
    return header + to_yaml(policy_entries(config))


def bundle_manifest(plugins: Mapping[str, str]) -> str:
    """The defaults bundle's package.json; ``plugins`` maps each plugin's package name to its version."""
    manifest = {
        "name": DEFAULTS_BUNDLE,
        "version": "0.0.0",
        "private": True,
        "description": "Generated by mu-dsh: site defaults for every user's dsh",
        # dsh resolves the packages a bundle's rows name through the bundle's own
        # dependencies, looked up from the bundle's directory.
        "dependencies": dict(plugins),
        "dsh": {"bundle": {"patch": "cordis.patch.yml"}},
    }
    return json.dumps(manifest, indent=2) + "\n"


def env_line(name: str, value: str) -> str:
    return f"{name}='{value}'"  # single quotes: no expansion; config.py refuses ' in these values


def env_block(llm_key: str, file_env: tuple[tuple[str, str], ...] = (), relay_url: str = "") -> str:
    lines = [ENV_BEGIN, "# Set by mu-dsh; lines below this block override it.", f"{LLM_KEY_ENV}={llm_key}"]
    if relay_url:
        lines.append(f"{RELAY_URL_ENV}={relay_url}")
    lines += [env_line(k, v) for k, v in file_env]
    return "\n".join(lines + [ENV_END]) + "\n"
