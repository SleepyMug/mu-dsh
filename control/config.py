"""Load and validate /etc/opt/mu-dsh/config.toml."""

from __future__ import annotations

import ipaddress
import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from control import dshenv


class ConfigError(Exception):
    pass


# The ChatGPT backend behind the shared sign-in, unless [codex] base_url says otherwise.
CODEX_BASE_URL = "https://chatgpt.com/backend-api"

@dataclass(frozen=True)
class Listen:
    host: str
    port: int

    @classmethod
    def parse(cls, value: str, where: str) -> "Listen":
        m = re.fullmatch(r"\[([0-9a-fA-F:.]+)\]:(\d+)|([^:\[\]]+):(\d+)", value or "")
        if not m:
            raise ConfigError(f"{where}: expected HOST:PORT (IPv6 as [ADDR]:PORT), got {value!r}")
        host = m.group(1) or m.group(3)
        port = int(m.group(2) or m.group(4))
        if not 1 <= port <= 65535:
            raise ConfigError(f"{where}: port {port} out of range")
        return cls(host, port)


@dataclass(frozen=True)
class GatewayConfig:
    listen: Listen
    public_url: str  # the main one, normalized, no trailing slash; empty: reachable by any of the host's own addresses
    session_max_age_days: int
    group: str  # group that may read gateway.json
    trusted_proxies: tuple[str, ...] = ()  # addresses or networks whose X-Forwarded-For the gateway believes
    public_urls: tuple[str, ...] = ()  # every URL users reach it at, the main one first; all share one path

    @property
    def base_path(self) -> str:
        """The path the gateway serves under (\"/dsh\" for https://example.com/dsh), or \"\" for the root."""
        return urlsplit(self.public_url).path


@dataclass(frozen=True)
class RelayConfig:
    listen: Listen

    @property
    def origin(self) -> str:
        host = f"[{self.listen.host}]" if ":" in self.listen.host else self.listen.host
        return f"http://{host}:{self.listen.port}"

    @property
    def base_url(self) -> str:
        return f"{self.origin}/v1"

    @property
    def codex_base_url(self) -> str:
        return f"{self.origin}/codex/v1"

    @property
    def deepseek_tools_url(self) -> str:
        return f"{self.origin}/deepseek/v1/tools"


@dataclass(frozen=True)
class DshConfig:
    version: str
    npm_registry: str
    port_base: int
    extra_args: tuple[str, ...]
    allow_scripts: tuple[str, ...]
    env: tuple[tuple[str, str], ...] = ()  # [dsh.env], in file order


@dataclass(frozen=True)
class RuntimeConfig:
    """Node.js, by absolute path: mu-dsh runs everything Node with these, never from PATH."""

    node: str
    npm: str


@dataclass(frozen=True)
class LlmConfig:
    base_url: str
    api_key: str
    provider_id: str
    display_name: str
    api: str
    default_model: str
    models: tuple[dict, ...] = field(default_factory=tuple)
    compat: dict | None = None
    default_explicit: bool = False  # default_model was set, rather than the first model


@dataclass(frozen=True)
class CodexConfig:
    """One ChatGPT sign-in shared through the relay (``mu-dsh codex login``)."""

    base_url: str  # the Codex backend
    provider_id: str
    display_name: str
    default_model: str  # empty: the default model is [llm]'s
    models: tuple[dict, ...] = ()  # empty: every chat model of the installed dsh's Codex catalog


@dataclass(frozen=True)
class DeepseekConfig:
    """DeepSeek's Search API for dsh's web_search tool, through the relay with the site's key."""

    api_key: str
    base_url: str  # the Search and Fetch API base; /search and /fetch are appended
    send_original_question: bool  # also send the start of the user's prompt with each search


@dataclass(frozen=True)
class Config:
    gateway: GatewayConfig
    relay: RelayConfig
    runtime: RuntimeConfig
    dsh: DshConfig
    llm: LlmConfig | None  # at least one of llm and codex is set
    codex: CodexConfig | None = None
    deepseek: DeepseekConfig | None = None

    @property
    def default_provider(self) -> tuple[str, str]:
        """The provider and model every user's dsh starts with."""
        if self.codex and self.codex.default_model:
            return self.codex.provider_id, self.codex.default_model
        assert self.llm is not None  # parse() guarantees one or the other
        return self.llm.provider_id, self.llm.default_model

    @property
    def public_host(self) -> str:
        return urlsplit(self.gateway.public_url).hostname or ""

    @property
    def public_hosts(self) -> list[str]:
        """The host names of every public URL, each once, the main one's first."""
        return list(dict.fromkeys(urlsplit(u).hostname or "" for u in self.gateway.public_urls))


# Packages whose npm install scripts dsh needs (as of dsh 0.2.1-rc.5); npm >= 11.20
# skips dependency install scripts that are not allowed by name.
DEFAULT_ALLOW_SCRIPTS = ["@deepseek-ai/dsh-subprocess-local", "koffi", "node-pty", "protobufjs", "@google/genai"]

_MODEL_KEYS = {
    "id": "id",
    "name": "name",
    "context_window": "contextWindow",
    "max_tokens": "maxTokens",
    "input": "input",
    "reasoning_efforts": "reasoningEfforts",
}


def _table(data: dict, key: str) -> dict:
    value = data.get(key, {})
    if not isinstance(value, dict):
        raise ConfigError(f"[{key}] must be a table")
    return value


def _str(table: dict, key: str, where: str, default: str | None = None) -> str:
    value = table.get(key, default)
    if value is None:
        raise ConfigError(f"{where}.{key} is required")
    if not isinstance(value, str):
        raise ConfigError(f"{where}.{key} must be a string")
    return value


def _int(table: dict, key: str, where: str, default: int) -> int:
    value = table.get(key, default)
    if not isinstance(value, int) or isinstance(value, bool):
        raise ConfigError(f"{where}.{key} must be an integer")
    return value


def _str_list(table: dict, key: str, where: str, default: list[str]) -> tuple[str, ...]:
    value = table.get(key, default)
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ConfigError(f"{where}.{key} must be a list of strings")
    return tuple(value)


def _abs_path(table: dict, key: str, where: str) -> str:
    value = _str(table, key, where)
    if not os.path.isabs(value):
        raise ConfigError(f"{where}.{key} must be an absolute path, got {value!r}")
    return value


def _http_url(value: str, where: str) -> str:
    parts = urlsplit(value)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ConfigError(f"{where} must be an http(s) URL, got {value!r}")
    return value.rstrip("/")


# One or more path segments of unreserved characters: what a proxy can put mu-dsh under.
_BASE_PATH = re.compile(r"(/[A-Za-z0-9._~-]+)+")


def _public_url(value: str) -> str:
    url = _http_url(value, "gateway.public_url")
    parts = urlsplit(url)
    if parts.query or parts.fragment or url.endswith(("?", "#")):
        raise ConfigError("gateway.public_url must not have a query or fragment")
    if parts.path and (
        not _BASE_PATH.fullmatch(parts.path) or any(seg in (".", "..") for seg in parts.path.split("/"))
    ):
        raise ConfigError(f"gateway.public_url: {parts.path!r} is not a plain path like /dsh")
    return url


def _public_urls(raw: object) -> tuple[str, ...]:
    """``public_url``: one URL, or a list of them, the main one first (what dsh advertises)."""
    if isinstance(raw, str):
        raw = [raw] if raw else []
    if not isinstance(raw, list) or not all(isinstance(u, str) and u for u in raw):
        raise ConfigError('gateway.public_url must be a URL, or a list of URLs ["https://...", "http://..."]')
    urls = tuple(_public_url(u) for u in raw)
    paths = {urlsplit(u).path for u in urls}
    if len(paths) > 1:
        raise ConfigError(
            "gateway.public_url: every URL must have the same path, since the gateway serves under one;"
            f" these have {', '.join(repr(p or '/') for p in sorted(paths))}"
        )
    seen: dict[str, str] = {}
    for url in urls:
        # The scheme a browser used is known only by the address it typed: one URL each.
        parts = urlsplit(url)
        authority = f"{parts.hostname}:{parts.port or (443 if parts.scheme == 'https' else 80)}"
        if authority in seen:
            raise ConfigError(f"gateway.public_url: {seen[authority]} and {url} name the same host and port")
        seen[authority] = url
    return urls


def _network(value: str, where: str) -> str:
    """An address (\"127.0.0.1\") or network (\"10.0.0.0/8\"), normalized."""
    try:
        network = ipaddress.ip_network(value, strict=True)
    except ValueError as e:
        raise ConfigError(f"{where}: {e}") from None
    return str(network.network_address) if network.num_addresses == 1 else str(network)


def _env(table: dict) -> tuple[tuple[str, str], ...]:
    raw = table.get("env", {})
    if not isinstance(raw, dict):
        raise ConfigError("[dsh.env] must be a table of NAME = \"value\"")
    env = []
    for name, value in raw.items():
        where = f"dsh.env.{name}"
        if not dshenv.NAME.fullmatch(name):
            raise ConfigError(f"{where}: not a valid environment variable name")
        if name.upper() in dshenv.RESERVED:
            raise ConfigError(f"{where}: mu-dsh sets this variable itself")
        if not isinstance(value, str):
            raise ConfigError(f"{where} must be a string")
        if "\n" in value or "\0" in value:
            raise ConfigError(f"{where} must be a single line")
        if "'" in value and not dshenv.launch_only(name):
            # Written to ~/.dsh/.env single-quoted, which has no escapes.
            raise ConfigError(f"{where} must not contain a single quote")
        env.append((name, value))
    return tuple(env)


def _model(raw: object, index: int, section: str = "llm") -> dict:
    where = f"{section}.models[{index}]"
    if not isinstance(raw, dict):
        raise ConfigError(f"{where} must be a table")
    model: dict = {}
    for key, value in raw.items():
        # Known snake_case keys map to dsh's camelCase; anything else passes through verbatim.
        model[_MODEL_KEYS.get(key, key)] = value
    if not isinstance(model.get("id"), str) or not model["id"]:
        raise ConfigError(f"{where}.id is required")
    efforts = model.get("reasoningEfforts")
    if isinstance(efforts, dict):
        model["reasoningEfforts"] = _efforts(efforts, f"{where}.reasoning_efforts")
    return model


def _efforts(efforts: dict, where: str) -> dict:
    """dsh spells "off sends nothing" as a level without a value (YAML null),
    which TOML cannot write; ``off = ""`` stands for it here."""
    result = {}
    for level, wire in efforts.items():
        if wire == "" and level == "off":
            result[level] = None
        elif not isinstance(wire, str) or not wire:
            raise ConfigError(f"{where}.{level} must be a non-empty string (only off may be \"\")")
        else:
            result[level] = wire
    return result


def parse(data: dict) -> Config:
    gw = _table(data, "gateway")
    public_urls = _public_urls(gw.get("public_url", ""))
    gateway = GatewayConfig(
        listen=Listen.parse(_str(gw, "listen", "gateway", "0.0.0.0:8080"), "gateway.listen"),
        public_url=public_urls[0] if public_urls else "",
        public_urls=public_urls,
        session_max_age_days=_int(gw, "session_max_age_days", "gateway", 30),
        group=_str(gw, "group", "gateway", "mu-dsh"),
        trusted_proxies=tuple(_network(n, "gateway.trusted_proxies") for n in _str_list(gw, "trusted_proxies", "gateway", [])),
    )

    rl = _table(data, "relay")
    relay = RelayConfig(listen=Listen.parse(_str(rl, "listen", "relay", "127.0.0.1:8401"), "relay.listen"))

    rt = _table(data, "runtime")
    runtime = RuntimeConfig(node=_abs_path(rt, "node", "runtime"), npm=_abs_path(rt, "npm", "runtime"))

    d = _table(data, "dsh")
    dsh = DshConfig(
        version=_str(d, "version", "dsh"),
        npm_registry=_str(d, "npm_registry", "dsh", ""),
        port_base=_int(d, "port_base", "dsh", 20000),
        extra_args=_str_list(d, "extra_args", "dsh", []),
        allow_scripts=_str_list(d, "allow_install_scripts", "dsh", DEFAULT_ALLOW_SCRIPTS),
        env=_env(d),
    )
    if not 1024 <= dsh.port_base <= 65000:
        raise ConfigError("dsh.port_base must be between 1024 and 65000")

    if "llm" not in data and "codex" not in data:
        raise ConfigError("configure an inference service: [llm], [codex], or both")
    llm = _llm(_table(data, "llm")) if "llm" in data else None
    codex = _codex(data["codex"], llm) if "codex" in data else None
    if codex and codex.default_model and llm and llm.default_explicit:
        raise ConfigError("set default_model in [llm] or in [codex], not both")
    if codex and not llm and not codex.default_model:
        raise ConfigError("codex.default_model is required without [llm]: it is everyone's default model")
    deepseek = _deepseek(_table(data, "deepseek")) if "deepseek" in data else None
    return Config(gateway=gateway, relay=relay, runtime=runtime, dsh=dsh, llm=llm, codex=codex, deepseek=deepseek)


def _deepseek(d: dict) -> DeepseekConfig:
    api_key = _str(d, "api_key", "deepseek")
    if not api_key:
        raise ConfigError("deepseek.api_key must not be empty")
    original = d.get("send_original_question", False)
    if not isinstance(original, bool):
        raise ConfigError("deepseek.send_original_question must be true or false")
    return DeepseekConfig(
        api_key=api_key,
        base_url=_http_url(_str(d, "base_url", "deepseek", "https://api.deepseek.com/v1/tools"), "deepseek.base_url"),
        send_original_question=original,
    )


def _llm(l: dict) -> LlmConfig:
    raw_models = l.get("models", [])
    if not isinstance(raw_models, list) or not raw_models:
        raise ConfigError("llm.models must list at least one model ([[llm.models]] tables)")
    models = tuple(_model(m, i) for i, m in enumerate(raw_models))
    ids = [m["id"] for m in models]
    default_model = _str(l, "default_model", "llm", ids[0])
    if default_model not in ids:
        raise ConfigError(f"llm.default_model {default_model!r} is not one of llm.models ({', '.join(ids)})")
    api = _str(l, "api", "llm", "openai-completions")
    if api not in ("openai-completions", "openai-responses", "anthropic-messages"):
        raise ConfigError("llm.api must be openai-completions, openai-responses or anthropic-messages")
    compat = l.get("compat")
    if compat is not None and not isinstance(compat, dict):
        raise ConfigError("llm.compat must be a table")
    return LlmConfig(
        base_url=_http_url(_str(l, "base_url", "llm"), "llm.base_url"),
        api_key=_str(l, "api_key", "llm", ""),
        provider_id=_provider_id(l, "llm", "mu-dsh"),
        display_name=_str(l, "display_name", "llm", "Company LLM"),
        api=api,
        default_model=default_model,
        models=models,
        compat=compat,
        default_explicit="default_model" in l,
    )


def _provider_id(table: dict, where: str, default: str) -> str:
    provider_id = _str(table, "provider_id", where, default)
    if not re.fullmatch(r"[a-z][a-z0-9-]*", provider_id):
        raise ConfigError(f"{where}.provider_id must be a lowercase hyphenated identifier")
    return provider_id


def _codex(c: object, llm: LlmConfig | None) -> CodexConfig:
    if not isinstance(c, dict):
        raise ConfigError("[codex] must be a table")
    provider_id = _provider_id(c, "codex", "mu-dsh-codex")
    if llm and provider_id == llm.provider_id:
        raise ConfigError(f"codex.provider_id must differ from llm.provider_id ({provider_id!r})")
    if provider_id == "openai-codex":
        # dsh's own route of that name signs in per user; this one goes through the relay.
        raise ConfigError("codex.provider_id must not be openai-codex, dsh's own Codex route")
    raw_models = c.get("models", [])
    if not isinstance(raw_models, list):
        raise ConfigError("codex.models must be [[codex.models]] tables")
    models = tuple(_model(m, i, "codex") for i, m in enumerate(raw_models))
    default_model = _str(c, "default_model", "codex", "")
    if default_model and models and default_model not in [m["id"] for m in models]:
        raise ConfigError(f"codex.default_model {default_model!r} is not one of codex.models")
    return CodexConfig(
        base_url=_http_url(_str(c, "base_url", "codex", CODEX_BASE_URL), "codex.base_url"),
        provider_id=provider_id,
        display_name=_str(c, "display_name", "codex", "ChatGPT (Codex)"),
        default_model=default_model,
        models=models,
    )


def load(path: Path) -> Config:
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except FileNotFoundError:
        raise ConfigError(f"{path}: not found") from None
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}: {e}") from None
    try:
        return parse(data)
    except ConfigError as e:
        raise ConfigError(f"{path}: {e}") from None


class ConfigFile:
    """config.toml on disk; ``load()`` re-reads it each time (for reloads)."""

    def __init__(self, path: Path):
        self.path = path

    def load(self) -> Config:
        return load(self.path)
