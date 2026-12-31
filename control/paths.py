"""Filesystem locations, and the gateway's account. Every one can be
overridden through the environment, which the unit tests and local
development runs use.

/opt/mu-dsh holds exactly what install.sh copies, /etc/opt/mu-dsh the
configuration, and /var/opt/mu-dsh everything written afterwards (the state,
the dsh installs, caches, the gateway's sign-in, the site skills).
/run/mu-dsh, which systemd creates and removes, holds the daemon's socket and
gateway.json."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Paths:
    config: Path  # admin-edited config.toml
    state_dir: Path  # users.json, session secret; root-only
    run_dir: Path  # gateway.json, pid file
    dsh_root: Path  # pinned dsh installs: versions/<v>, current -> versions/<v>
    npm_cache: Path
    plugins_source: Path  # the built dsh plugins install.sh copies from plugins/, one directory each
    gateway_state_dir: Path  # the gateway's own state, writable by it: the shared ChatGPT sign-in
    gateway_src: Path  # the gateway's code, for `mu-dsh codex login`
    skills_dir: Path  # site skills every user's dsh lists (skills.py)
    builtin_skills: Path  # the skills mu-dsh ships, which install.sh copies from skills/ (sitelayers.py)
    service_user: str  # the account the gateway runs as (install.sh's SVC_USER)

    @property
    def users_file(self) -> Path:
        return self.state_dir / "users.json"

    @property
    def users_lock(self) -> Path:
        return self.state_dir / "users.lock"

    @property
    def session_secret(self) -> Path:
        return self.state_dir / "session-secret"

    @property
    def codex_credentials(self) -> Path:
        return self.gateway_state_dir / "codex.json"

    @property
    def gateway_state(self) -> Path:
        return self.run_dir / "gateway.json"

    @property
    def control_socket(self) -> Path:
        return self.run_dir / "control.sock"

    @property
    def pid_file(self) -> Path:
        return self.run_dir / "mu-dsh.pid"

    @classmethod
    def from_env(cls) -> "Paths":
        env = os.environ
        return cls(
            config=Path(env.get("MU_DSH_CONFIG", "/etc/opt/mu-dsh/config.toml")),
            state_dir=Path(env.get("MU_DSH_STATE_DIR", "/var/opt/mu-dsh/state")),
            run_dir=Path(env.get("MU_DSH_RUN_DIR", "/run/mu-dsh")),
            dsh_root=Path(env.get("MU_DSH_DSH_ROOT", "/var/opt/mu-dsh/dsh")),
            npm_cache=Path(env.get("MU_DSH_NPM_CACHE", "/var/opt/mu-dsh/cache/npm")),
            plugins_source=Path(env.get("MU_DSH_PLUGINS_DIR", "/opt/mu-dsh/plugins")),
            gateway_state_dir=Path(env.get("MU_DSH_GATEWAY_STATE_DIR", "/var/opt/mu-dsh/gateway")),
            gateway_src=Path(env.get("MU_DSH_GATEWAY_SRC", "/opt/mu-dsh/gateway/src")),
            skills_dir=Path(env.get("MU_DSH_SKILLS_DIR", "/var/opt/mu-dsh/skills")),
            builtin_skills=Path(env.get("MU_DSH_BUILTIN_SKILLS_DIR", "/opt/mu-dsh/skills")),
            service_user=env.get("MU_DSH_SERVICE_USER", "mu-dsh"),
        )
