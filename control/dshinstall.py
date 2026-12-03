"""Install the pinned @deepseek-ai/dsh under /var/opt/mu-dsh/dsh.

Layout::

    /var/opt/mu-dsh/dsh/versions/<version>/   npm -g --prefix install
    /var/opt/mu-dsh/dsh/current -> versions/<version>
    /var/opt/mu-dsh/dsh/bin/dsh               runs the current version with the configured node

Each version installs into a temporary directory and is renamed into place,
so a failed install never leaves a half-populated version behind. Node and
npm are the ones config.toml names, by absolute path; npm runs as a script
of that node, so nothing depends on PATH.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Callable

from control.config import DshConfig, RuntimeConfig

PACKAGE = "@deepseek-ai/dsh"
NODE_MIN = (23, 6)  # the gateway runs its TypeScript directly


class InstallError(Exception):
    pass


def check_node(node: str) -> str:
    """``node`` if it runs and is new enough; returns its version."""
    if not os.path.isfile(node) or not os.access(node, os.X_OK):
        raise InstallError(f"runtime.node {node} is not an executable file")
    try:
        version = subprocess.run(
            [node, "-p", "process.versions.node"], capture_output=True, text=True, check=True, timeout=30
        ).stdout.strip()
        parts = tuple(int(n) for n in version.split(".")[:2])
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        raise InstallError(f"runtime.node {node} does not run: {e}") from None
    if parts < NODE_MIN:
        raise InstallError(f"runtime.node {node} is Node.js {version}; mu-dsh needs {NODE_MIN[0]}.{NODE_MIN[1]} or newer")
    return version


def check_npm(npm: str) -> None:
    if not os.path.isfile(npm):
        raise InstallError(f"runtime.npm {npm} is not a file")


class DshInstaller:
    def __init__(self, root: Path, npm_cache: Path, log: Callable[[str], None] = print):
        self.root = root
        self.npm_cache = npm_cache
        self.log = log

    def version_dir(self, version: str) -> Path:
        return self.root / "versions" / version

    def package_dir(self, version: str) -> Path:
        return self._package_dir(self.version_dir(version))

    def entry_script(self, version: str) -> Path:
        return self.package_dir(version) / "lib" / "bin.js"

    @property
    def launcher(self) -> Path:
        return self.root / "bin" / "dsh"

    def write_launcher(self, version: str, node: str) -> None:
        """The shell `dsh`: dsh's own bin finds node on PATH, which mu-dsh does not rely on.
        Like the dsh mu-dsh runs (supervisor.py), it gets node's directory on its PATH,
        for the tools dsh starts that run `node` by name."""
        text = (
            f"#!/bin/sh\n# Written by mu-dsh: dsh {version} on the configured node.\n"
            f'PATH={_sh(str(Path(node).parent))}:"$PATH"\nexport PATH\n'
            f'exec {_sh(node)} {_sh(str(self.entry_script(version)))} "$@"\n'
        )
        self.launcher.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(self.launcher.parent, 0o755)
        try:
            if self.launcher.read_text() == text:
                return
        except FileNotFoundError:
            pass
        tmp = self.launcher.with_name("dsh.tmp")
        tmp.write_text(text)
        os.chmod(tmp, 0o755)
        os.replace(tmp, self.launcher)

    def is_installed(self, version: str) -> bool:
        return self._installed_version(self.version_dir(version)) == version

    def ensure(self, dsh: DshConfig, runtime: RuntimeConfig) -> Path:
        """Make ``current`` point at an install of ``dsh.version``; return its directory."""
        target = self.version_dir(dsh.version)
        if not self.is_installed(dsh.version):
            check_node(runtime.node)
            check_npm(runtime.npm)
            self._install(dsh, runtime, target)
        self._switch_current(dsh.version)
        return target

    # -- internals -----------------------------------------------------------

    @staticmethod
    def _package_dir(install_dir: Path) -> Path:
        return install_dir / "lib" / "node_modules" / "@deepseek-ai" / "dsh"

    def _installed_version(self, install_dir: Path) -> str | None:
        try:
            return json.loads((self._package_dir(install_dir) / "package.json").read_text()).get("version")
        except (FileNotFoundError, json.JSONDecodeError):
            return None

    def _install(self, dsh: DshConfig, runtime: RuntimeConfig, target: Path) -> None:
        tmp = target.with_name(target.name + ".tmp")
        shutil.rmtree(tmp, ignore_errors=True)
        tmp.mkdir(parents=True)
        cmd = [runtime.node, runtime.npm, "install", "--global", "--prefix", str(tmp), "--no-fund", "--no-audit"]
        cmd += ["--cache", str(self.npm_cache)]
        if dsh.npm_registry:
            cmd += ["--registry", dsh.npm_registry]
        if dsh.allow_scripts:
            # npm >= 11.20 skips dependency install scripts unless allowed by name;
            # dsh needs them (native terminal, spawn helper).
            cmd.append("--allow-scripts=" + ",".join(dsh.allow_scripts))
        cmd.append(f"{PACKAGE}@{dsh.version}")
        self.log(f"installing {PACKAGE}@{dsh.version} into {target}")
        # Packages' install scripts run `node` by name: give them the configured one.
        env = {**os.environ, "PATH": f"{Path(runtime.node).parent}:{os.environ.get('PATH', '/usr/bin:/bin')}"}
        proc = subprocess.run(cmd, env=env)
        got = self._installed_version(tmp) if proc.returncode == 0 else None
        if got != dsh.version:
            shutil.rmtree(tmp, ignore_errors=True)
            if proc.returncode != 0:
                raise InstallError(f"npm install failed with exit code {proc.returncode}")
            raise InstallError(f"npm installed {PACKAGE} {got!r}, expected {dsh.version!r}")
        shutil.rmtree(target, ignore_errors=True)
        os.replace(tmp, target)
        for path in [self.root, self.root / "versions", target]:
            os.chmod(path, 0o755)

    def _switch_current(self, version: str) -> None:
        current = self.root / "current"
        previous = os.readlink(current) if current.is_symlink() else None
        wanted = os.path.join("versions", version)
        if previous == wanted:
            return
        link_tmp = self.root / "current.tmp"
        if link_tmp.is_symlink() or link_tmp.exists():
            link_tmp.unlink()
        os.symlink(wanted, link_tmp)
        os.replace(link_tmp, current)
        self.log(f"dsh {version} is now current")
        # Keep the current and the previously current version; drop the rest.
        keep = {version, Path(previous).name if previous else None}
        for entry in (self.root / "versions").iterdir():
            if entry.name not in keep:
                self.log(f"removing old dsh install {entry}")
                shutil.rmtree(entry, ignore_errors=True)


def _sh(word: str) -> str:
    return "'" + word.replace("'", "'\\''") + "'"
