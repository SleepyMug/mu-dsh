"""User lifecycle as the CLI drives it. A managed user is a registry entry, a
Unix account, and the ~/.dsh mu-dsh provisions in it:

* `create`/`delete`: mu-dsh creates the account and deletes it, home and all;
* `add`/`remove`: the account already exists and stays; mu-dsh only adds the
  registry entry, and on removal deletes ~/.dsh, which is its own.
"""

from __future__ import annotations

import time
from typing import Callable

from control import passwords
from control.accounts import AccountError, Accounts
from control.pidfile import PidFile
from control.provision import Provisioner
from control.state import StateFile
from control.users import User, UserError, UserStore


class UserAdmin:
    def __init__(
        self,
        store: UserStore,
        accounts: Accounts,
        provisioner: Provisioner,
        pid_file: PidFile,
        state_file: StateFile,
        *,
        say: Callable[[str], None] = print,
        sleep: Callable[[float], None] = time.sleep,
        release_timeout: float = 20.0,
    ):
        self.store = store
        self.accounts = accounts
        self.provisioner = provisioner
        self.pid_file = pid_file
        self.state_file = state_file
        self.say = say
        self.sleep = sleep
        self.release_timeout = release_timeout

    def create(self, name: str, password: str, port_base: int) -> User:
        """A new Unix account, without a password, and a web password."""
        password_hash = self._new(name, password)
        self.accounts.create(name)
        try:
            user = self.store.add(name, port_base, password_hash, owned=True)
        except BaseException:
            self.accounts.delete(name)
            raise
        self._reload()
        return user

    def add(self, name: str, password: str, port_base: int, allow_privileged: bool = False) -> User:
        """Serve an existing account, which keeps everything it has; it gets a web password."""
        password_hash = self._new(name, password)
        self.accounts.check_adoptable(name, allow_privileged)
        user = self.store.add(name, port_base, password_hash, owned=False)
        self._reload()
        return user

    def delete(self, name: str) -> None:
        """Stop serving a user mu-dsh created, and delete their account and home."""
        if not self.store.require(name).owned:
            raise UserError(f"mu-dsh did not create {name}'s account, so it does not delete it; use `user remove`")
        self._release(name)
        self.accounts.delete(name)

    def remove(self, name: str) -> None:
        """Stop serving an existing account, and delete its ~/.dsh; the account stays."""
        if self.store.require(name).owned:
            raise UserError(f"mu-dsh created {name}'s account; use `user delete`, which deletes it too")
        try:
            account = self.accounts.lookup(name)
        except AccountError:
            account = None  # gone from the system already, home and all
        self._release(name)
        if account is not None:
            self.provisioner.delete_dsh_home(account)

    def _new(self, name: str, password: str) -> str:
        if name in self.store.load():
            raise UserError(f"{name} is already managed")
        passwords.check(password)
        return passwords.hash_password(password)

    def _release(self, name: str) -> None:
        """Drop the user and wait until their dsh has stopped."""
        self.store.remove(name)
        if self._reload():
            self._wait_released(name)

    def set_password(self, name: str, password: str) -> None:
        passwords.check(password)
        self.store.set_password_hash(name, passwords.hash_password(password))  # read at the next sign-in; no reload

    def set_enabled(self, name: str, enabled: bool) -> None:
        self.store.set_enabled(name, enabled)
        self._reload()

    def rotate_llm_key(self, name: str) -> None:
        self.store.rotate_llm_key(name)
        self._reload()

    def _reload(self) -> bool:
        if self.pid_file.request_reload():
            self.say("mu-dsh reloaded")
            return True
        self.say("mu-dsh is not running; changes apply when it starts")
        return False

    def _wait_released(self, name: str) -> None:
        """Wait until the daemon has dropped the user (it publishes before stopping
        their dsh), so deleting the account cannot race a restart."""
        waited = 0.0
        while waited < self.release_timeout:
            published = (self.state_file.read() or {}).get("users", {})
            if name not in published:
                return
            self.sleep(0.2)
            waited += 0.2
        self.say(f"warning: mu-dsh did not release {name} within {self.release_timeout:.0f}s; deleting anyway")
