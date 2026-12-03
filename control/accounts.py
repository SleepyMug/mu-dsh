"""The Unix accounts mu-dsh's users run as, each user's dsh apart from the others.

mu-dsh creates accounts (`user create`) and deletes them (`user delete`);
those have no password (useradd leaves it locked), so nobody logs in to them
with one. It can also serve an account that already exists (`user add`),
which it then never deletes; `check_adoptable` decides which may be. Either
way the web sign-in password is mu-dsh's own (passwords.py)."""

from __future__ import annotations

import grp
import os
import pwd
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

USERNAME_RE = re.compile(r"[a-z_][a-z0-9_-]{0,31}")
# Groups whose members are root, or one password away from it: an account in
# one of these is that powerful from the web too, through its agent's shell.
PRIVILEGED_GROUPS = frozenset({"root", "sudo", "wheel", "admin", "docker", "lxd", "incus-admin", "libvirt", "disk"})


class AccountError(Exception):
    pass


@dataclass(frozen=True)
class Account:
    name: str
    uid: int
    gid: int
    groups: tuple[int, ...]
    home: str
    shell: str

    @property
    def dsh_home(self) -> str:
        return os.path.join(self.home, ".dsh")

    def popen_kwargs(self) -> dict:
        """Credentials for subprocess.Popen. As root, switch to the account;
        unprivileged (development runs) only the invoking user can be served."""
        if os.geteuid() == 0:
            return {"user": self.uid, "group": self.gid, "extra_groups": list(self.groups)}
        if self.uid != os.geteuid():
            raise PermissionError(f"not root: cannot run processes as {self.name}")
        return {}

    def base_env(self, path: str) -> dict[str, str]:
        return {
            "HOME": self.home,
            "USER": self.name,
            "LOGNAME": self.name,
            "SHELL": self.shell,
            "PATH": path,
            "LANG": os.environ.get("LANG", "C.UTF-8"),
        }


def check_name(name: str) -> None:
    if not USERNAME_RE.fullmatch(name):
        raise AccountError(f"invalid user name {name!r} (lowercase letters, digits, '_' and '-'; at most 32)")


Runner = Callable[..., subprocess.CompletedProcess]


def uid_range(login_defs: Path) -> tuple[int, int]:
    """The UIDs of ordinary (not system) accounts: UID_MIN..UID_MAX of login.defs."""
    values = {"UID_MIN": 1000, "UID_MAX": 60000}
    try:
        for line in login_defs.read_text().splitlines():
            fields = line.split()
            if len(fields) == 2 and fields[0] in values and fields[1].isdigit():
                values[fields[0]] = int(fields[1])
    except FileNotFoundError:
        pass
    return values["UID_MIN"], values["UID_MAX"]


class Accounts:
    """Creates, inspects, and deletes Unix accounts with the shadow-utils tools."""

    def __init__(
        self,
        run: Runner = subprocess.run,
        sleep: Callable[[float], None] = time.sleep,
        login_defs: Path = Path("/etc/login.defs"),
    ):
        self.run = run
        self.sleep = sleep
        self.login_defs = login_defs

    def exists(self, name: str) -> bool:
        try:
            pwd.getpwnam(name)
        except KeyError:
            return False
        return True

    def lookup(self, name: str) -> Account:
        """The account, or AccountError when it does not exist or may not be managed."""
        check_name(name)
        try:
            entry = pwd.getpwnam(name)
        except KeyError:
            raise AccountError(f"no Unix account named {name!r}") from None
        if entry.pw_uid == 0:
            raise AccountError("refusing to manage root")
        if not os.path.isdir(entry.pw_dir):
            raise AccountError(f"{name}'s home directory {entry.pw_dir} does not exist")
        return Account(
            name=name,
            uid=entry.pw_uid,
            gid=entry.pw_gid,
            groups=tuple(os.getgrouplist(name, entry.pw_gid)),
            home=entry.pw_dir,
            shell=entry.pw_shell or "/bin/sh",
        )

    def check_adoptable(self, name: str, allow_privileged: bool = False) -> Account:
        """The existing account `user add` may serve, or AccountError saying why not:
        it must be an ordinary account (which also rules out root and mu-dsh's own
        service account), have its home directory, and have no ~/.dsh, which mu-dsh
        creates and later deletes as its own."""
        account = self.lookup(name)
        low, high = uid_range(self.login_defs)
        if not low <= account.uid <= high:
            raise AccountError(f"{name} is a system account (uid {account.uid}, outside {low}..{high})")
        if os.path.lexists(account.dsh_home):
            raise AccountError(f"{name} already has {account.dsh_home}; mu-dsh only adds accounts without one")
        privileged = sorted(self.group_names(account) & PRIVILEGED_GROUPS)
        if privileged and not allow_privileged:
            raise AccountError(
                f"{name} is in {', '.join(privileged)}, so their dsh could act as root from the web; "
                "pass --allow-privileged to add them anyway"
            )
        return account

    @staticmethod
    def group_names(account: Account) -> set[str]:
        names = set()
        for gid in account.groups:
            try:
                names.add(grp.getgrgid(gid).gr_name)
            except KeyError:
                pass
        return names

    def create(self, name: str) -> None:
        check_name(name)
        if self.exists(name):
            raise AccountError(f"a Unix account named {name!r} already exists; mu-dsh only manages accounts it creates")
        self._run(["useradd", "--create-home", "--shell", "/bin/bash", "--comment", "mu-dsh user", name])

    def delete(self, name: str) -> None:
        """End the account's processes, then remove it with its home directory."""
        if not self.exists(name):
            return
        self.lookup(name)  # refuses root
        self._run(["pkill", "-TERM", "-u", name], ok=(0, 1))
        for _ in range(50):
            if self._run(["pgrep", "-u", name], ok=(0, 1)).returncode == 1:
                break
            self.sleep(0.1)
        else:
            self._run(["pkill", "-KILL", "-u", name], ok=(0, 1))
        self._run(["userdel", "--remove", name], ok=(0, 6))  # 6: already gone

    def _run(self, cmd: list[str], *, ok: tuple[int, ...] = (0,)) -> subprocess.CompletedProcess:
        proc = self.run(cmd, capture_output=True, text=True)
        if proc.returncode not in ok:
            raise AccountError(f"{cmd[0]} failed ({proc.returncode}): {proc.stderr.strip()}")
        return proc
