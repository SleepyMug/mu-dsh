"""``mu-dsh codex login|status|logout``: the shared ChatGPT sign-in.

The credential, ``/var/opt/mu-dsh/gateway/codex.json``, belongs to the
gateway's user: the relay refreshes it and writes it back. So these commands
run the gateway's own tool (gateway/src/codexcli.ts) as that user; root only
launches it. Root never opens anything in the gateway's state directory, which
that less privileged user controls (a planted symlink would otherwise turn a
write into one at a path of the user's choosing), and the sign-in, which talks
to OpenAI, does not run as root.
"""

from __future__ import annotations

import os
import pwd
import subprocess
from pathlib import Path


class CodexAuthError(Exception):
    pass


class CodexSignIn:
    def __init__(self, script: Path, credentials: Path, service_user: str):
        self.script = script
        self.credentials = credentials
        self.service_user = service_user

    def signed_in(self) -> bool:
        return self.credentials.exists()

    def run(self, command: str, node: str) -> int:
        """Run ``login``, ``status`` or ``logout`` on the terminal; returns its exit status."""
        try:
            result = subprocess.run(
                [node, str(self.script), command, str(self.credentials)],
                cwd="/",
                env=self._env(),
                **self._credentials(),
            )
        except OSError as e:
            raise CodexAuthError(f"cannot run {self.script}: {e}") from None
        except KeyboardInterrupt:
            raise CodexAuthError("cancelled") from None
        return result.returncode

    def _credentials(self) -> dict:
        """As root, become the gateway's user; unprivileged (development runs), stay ourselves."""
        if os.geteuid() != 0:
            return {}
        try:
            account = pwd.getpwnam(self.service_user)
        except KeyError:
            raise CodexAuthError(f"the gateway's user {self.service_user} does not exist; run install.sh") from None
        return {"user": account.pw_uid, "group": account.pw_gid, "extra_groups": []}

    def _env(self) -> dict[str, str]:
        env = dict(os.environ)
        if os.geteuid() == 0:
            env.update(HOME="/", USER=self.service_user, LOGNAME=self.service_user)
        return env
