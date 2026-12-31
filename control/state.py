"""Files the control plane shares with the gateway.

``/run/mu-dsh/gateway.json`` is the only interface between the Python control
plane and the Node gateway. Format (version 1)::

    {
      "version": 1,
      "node": "/abs/path/to/node",
      "gateway": {"listen_host", "listen_port", "public_url", "public_urls", "base_path",
                  "trusted_proxies", "session_max_age_days"},
      "session_secret": "...",
      "control_socket": "/run/mu-dsh/control.sock",
      "relay": {"listen_host", "listen_port", "upstream" (null without [llm]), "api_key",
                "codex": {"upstream", "credentials", "responses", "image_model"} or null,
                "deepseek": {"upstream", "api_key"} or null},
      "users": {
        "<name>": {"port", "llm_key", "enabled", "up", "token", "error", "mode"}
      }
    }

``node`` is the configured Node.js, which `mu-dsh gateway` runs the gateway
with (config.toml itself is root's alone). ``token`` is the user's current dsh
launch token, or null while it is not up. ``public_url`` is the main public
URL, ``public_urls`` every one (the main first), whose schemes say which
hosts browsers reach over HTTPS. ``base_path`` is their shared
path ("/dsh", or "" for the root): the gateway serves everything under it.
``trusted_proxies`` lists the addresses and networks ("10.0.0.0/8") whose
X-Forwarded-For the gateway believes.
``mode`` is "normal" or "recovery". Passwords are checked and workspace
actions requested over ``control_socket`` (see controlserver.py), never
through here.

``relay.codex`` is the Codex backend and the gateway's own file holding the
shared ChatGPT sign-in, which ``mu-dsh codex login`` writes as the gateway's
user (codexauth.py) and the relay refreshes (gateway/src/codex.ts).
``responses`` says whether ``[codex]`` offers its models to users' dsh;
``image_model`` is the Codex model that draws images on the sign-in
(gateway/src/images.ts), or null when there is none. ``relay.codex`` is null
when neither applies.
"""

from __future__ import annotations

import grp
import json
import os
import secrets
from pathlib import Path

from control.config import CODEX_BASE_URL, Config
from control.users import User


def render(
    config: Config,
    users: dict[str, User],
    session_secret: str,
    control_socket: str,
    status: dict[str, dict],
    codex_credentials: str = "",
    image_model: str | None = None,
) -> dict:
    """Build the gateway.json payload from configuration, users, and process status."""
    return {
        "version": 1,
        "node": config.runtime.node,
        "gateway": {
            "listen_host": config.gateway.listen.host,
            "listen_port": config.gateway.listen.port,
            "public_url": config.gateway.public_url,
            "public_urls": list(config.gateway.public_urls),
            "base_path": config.gateway.base_path,
            "trusted_proxies": list(config.gateway.trusted_proxies),
            "session_max_age_days": config.gateway.session_max_age_days,
        },
        "session_secret": session_secret,
        "control_socket": control_socket,
        "relay": {
            "listen_host": config.relay.listen.host,
            "listen_port": config.relay.listen.port,
            "upstream": config.llm.base_url if config.llm else None,
            "api_key": config.llm.api_key if config.llm else "",
            "codex": (
                {
                    "upstream": config.codex.base_url if config.codex else CODEX_BASE_URL,
                    "credentials": codex_credentials,
                    "responses": config.codex is not None,
                    "image_model": image_model,
                }
                if config.codex or image_model
                else None
            ),
            "deepseek": (
                {"upstream": config.deepseek.base_url, "api_key": config.deepseek.api_key} if config.deepseek else None
            ),
        },
        "users": {
            name: {
                "port": u.port,
                "llm_key": u.llm_key,
                "enabled": u.enabled,
                "up": bool(status.get(name, {}).get("up")),
                "token": status.get(name, {}).get("token"),
                "error": status.get(name, {}).get("error"),
                "mode": status.get(name, {}).get("mode", "normal"),
            }
            for name, u in sorted(users.items())
        },
    }


class StateFile:
    """gateway.json, replaced atomically and readable by root and the gateway's group only."""

    def __init__(self, path: Path):
        self.path = path

    def write(self, payload: dict, group: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640)
        with os.fdopen(fd, "w") as f:
            json.dump(payload, f, indent=2)
            f.write("\n")
        if os.geteuid() == 0:
            try:
                os.chown(tmp, 0, grp.getgrnam(group).gr_gid)
            except KeyError:
                pass  # group missing: file stays root-only, the gateway will report it cannot read
        os.chmod(tmp, 0o640)
        os.replace(tmp, self.path)

    def read(self) -> dict | None:
        try:
            return json.loads(self.path.read_text())
        except (FileNotFoundError, PermissionError, json.JSONDecodeError):
            return None


class SessionSecret:
    """The key the gateway signs its session cookies with; created on first use."""

    def __init__(self, path: Path):
        self.path = path

    def get(self) -> str:
        try:
            return self.path.read_text().strip()
        except FileNotFoundError:
            pass
        self.path.parent.mkdir(parents=True, exist_ok=True)
        secret = secrets.token_urlsafe(48)
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(secret + "\n")
        return secret
