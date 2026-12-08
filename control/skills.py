"""Site skills: knowledge, documents and scripts every user's dsh can use.

Each skill is one directory under /var/opt/mu-dsh/skills, as dsh expects a
skill to be: a ``SKILL.md`` (YAML frontmatter with ``name`` and
``description``, then instructions) and any files it refers to, such as
``docs/`` and ``scripts/``. The defaults bundle mounts a second instance of
dsh's own filesystem skill provider on that directory (managed.py), so dsh
lists these skills next to each user's own, which win on a name clash, and
tells the model the skill's directory when it loads one.

``mu-dsh skill add NAME SOURCE`` copies a directory there: root-owned and
readable by every local account, scripts kept executable, ``.git`` left
out; it writes a ``SKILL.md`` from ``--description`` when the directory has
none. dsh watches the directory, so changes need no restart.

Symbolic links are copied as links when they point within the skill, to a
file, a directory, or another link there (which is judged on its own);
they are rewritten as relative links, so they point into the copy. Or when they are
absolute and point to something only root can change: the target and every
directory on its real path root-owned and writable by no one else, and for a
directory, everything in it too. dsh follows links in site skills as
trusted, so anything else would let another account change what every
user's agents read and run. ``skill list`` checks the links again.
"""

from __future__ import annotations

import json
import os
import pwd
import re
import shutil
import stat
from dataclasses import dataclass
from pathlib import Path

# dsh's rule for skill names (dsh-skill's isSkillName).
NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
MAX_NAME = 64
MAX_DESCRIPTION = 1024
SKILL_FILE = "SKILL.md"
SKIPPED = {".git"}  # never copied
LISTED_ENTRIES = 40  # at most this many of the directory's entries named in a generated SKILL.md


class SkillError(Exception):
    pass


def _inside(path: Path, base: Path) -> bool:
    return path == base or base in path.parents


def _changeable(path: Path, st: os.stat_result) -> str | None:
    """Why someone other than root could change ``path``, or None."""
    if st.st_uid != 0:
        try:
            owner = pwd.getpwuid(st.st_uid).pw_name
        except KeyError:
            owner = f"uid {st.st_uid}"
        return f"{path} is owned by {owner}, not root"
    if st.st_mode & 0o002 or (st.st_mode & 0o020 and st.st_gid != 0):
        return f"{path} is writable by {'others' if st.st_mode & 0o002 else 'its group'}"
    return None


def untrusted(target: Path) -> str | None:
    """Why someone other than root could change ``target`` (a real path: no links in
    it), or None: it and every directory above it, and for a directory everything in
    it, are root's alone. Links inside a directory may only point within it."""
    for path in [*reversed(target.parents), target]:
        if why := _changeable(path, path.stat()):
            return why
    if not target.is_dir():
        return None
    for top, dirs, files in os.walk(target):
        for entry in [*dirs, *files]:
            path = Path(top, entry)
            st = path.lstat()
            if stat.S_ISLNK(st.st_mode):
                if not _inside(Path(os.path.realpath(path)), target):
                    return f"{path}, in it, links out of it"
            elif why := _changeable(path, st):
                return why
    return None


def pointee(link: Path) -> Path:
    """What ``link`` names, one step on: the directories on the way resolved (so ``a/..``
    goes where it really goes), its last component not followed. If that is a link too,
    it is judged on its own."""
    step = link.parent / os.readlink(link)
    if step.name in ("", ".", ".."):
        return Path(os.path.realpath(step))
    return Path(os.path.realpath(step.parent)) / step.name


def link_problem(link: Path, base: Path) -> str | None:
    """Why the symbolic link ``link``, in the skill directory ``base`` (a real path),
    may not be kept, or None. A link may point within the skill (to a file, a directory,
    or another link there, itself judged by this), or out of it by an absolute path to
    what only root can change."""
    text = os.readlink(link)
    named = pointee(link)
    if _inside(named, base):
        return None if os.path.lexists(named) else f"{link} -> {text} points to nothing"
    if not os.path.isabs(text):
        return f"{link} -> {text} leaves the skill directory; only an absolute link may point outside it"
    try:
        target = Path(os.path.realpath(link, strict=True))
    except (OSError, RuntimeError):
        return f"{link} -> {text} points to nothing"
    if why := untrusted(target):
        return f"{link} -> {text}: {why}"
    return None


@dataclass(frozen=True)
class Skill:
    name: str
    description: str  # from SKILL.md, or what is wrong with it
    files: int
    size: int  # bytes
    valid: bool = True


def check_name(name: str) -> None:
    if not NAME.fullmatch(name) or len(name) > MAX_NAME:
        raise SkillError(
            f"invalid skill name {name!r}: lowercase letters and digits in words joined by single hyphens"
            f" (like company-kb), at most {MAX_NAME} characters"
        )


def frontmatter(text: str) -> dict[str, str] | None:
    """The frontmatter's top-level ``key: value`` lines, unquoted; None without frontmatter.
    Enough to check name and description; dsh parses the YAML in full."""
    lines = text.splitlines()
    if not lines or lines[0].rstrip() != "---":
        return None
    fields: dict[str, str] = {}
    block: str | None = None  # the key a `>` or `|` block scalar is being collected for
    for line in lines[1:]:
        if line.rstrip() == "---":
            return fields
        if block is not None and (line.startswith((" ", "\t")) or not line.strip()):
            fields[block] = f"{fields[block]} {line.strip()}".strip()
            continue
        block = None
        m = re.match(r"([A-Za-z_][A-Za-z0-9_-]*):\s*(.*?)\s*$", line)
        if not m:
            continue
        key, value = m.groups()
        if value in (">", "|", ">-", "|-", ">+", "|+"):
            block, value = key, ""
        elif len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            try:
                value = json.loads(value) if value[0] == '"' else value[1:-1].replace("''", "'")
            except ValueError:
                value = value[1:-1]
        fields[key] = value
    return None


def skill_text(name: str, description: str, entries: list[str]) -> str:
    """A SKILL.md for a directory of knowledge: what it is for, and what is in it."""
    shown = entries[:LISTED_ENTRIES]
    listing = "\n".join(f"- `{e}`" for e in shown)
    if len(entries) > len(shown):
        listing += f"\n- ... and {len(entries) - len(shown)} more"
    start = next((f"\nStart with `{e}`.\n" for e in entries if e.lower() in ("readme.md", "readme", "index.md")), "")
    return (
        "---\n"
        f"name: {name}\n"
        f"description: {json.dumps(description, ensure_ascii=False)}\n"
        "---\n"
        f"# {name}\n\n"
        f"{description}\n\n"
        "Everything this skill refers to is in its base directory. Read the files there as\n"
        "needed; scripts can be run from where they are. The directory is read-only: write\n"
        "any output elsewhere.\n\n"
        f"{listing}\n{start}"
    )


class SiteSkills:
    def __init__(self, root: Path):
        self.root = root
        # Built here, then renamed into place: on the same filesystem, outside what dsh watches.
        self.staging = root.with_name(root.name + ".staging")

    def path(self, name: str) -> Path:
        check_name(name)
        return self.root / name

    def list(self) -> list[Skill]:
        if not self.root.is_dir():
            return []
        return [self._describe(d) for d in sorted(self.root.iterdir()) if d.is_dir() and not d.is_symlink()]

    def add(self, name: str, source: Path, description: str | None = None) -> Skill:
        target = self.path(name)
        source = source.resolve()
        if not source.is_dir():
            raise SkillError(f"{source} is not a directory")
        if source == target or target in source.parents:
            raise SkillError(f"{source} is already under {self.root}; edit it there")
        own = source / SKILL_FILE
        if own.is_file():
            if description is not None:
                raise SkillError(f"{own} already says what the skill is for; edit its description instead of --description")
            self._check_skill_file(name, own.read_text(encoding="utf-8", errors="replace"), own)
        elif description is None:
            raise SkillError(f"{source} has no {SKILL_FILE}; give --description to say what it is for and when to use it")
        else:
            description = description.strip()
            if not description or len(description) > MAX_DESCRIPTION:
                raise SkillError(f"--description must be 1 to {MAX_DESCRIPTION} characters")
        if problems := self._problems(source):
            more = f" (and {len(problems) - 5} more)" if len(problems) > 5 else ""
            raise SkillError(
                "cannot copy " + "; ".join(problems[:5]) + more + ". Links may point within the skill directory,"
                " or be absolute and point to files only root can change"
            )

        self.staging.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.staging, 0o700)
        new = self.staging / f"new-{name}"
        old = self.staging / f"old-{name}"
        for leftover in (new, old):
            shutil.rmtree(leftover, ignore_errors=True)
        try:
            shutil.copytree(source, new, symlinks=True, ignore=shutil.ignore_patterns(*SKIPPED))
            self._relink(source, new)
            if description is not None:
                (new / SKILL_FILE).write_text(skill_text(name, description, self._entries(new)), encoding="utf-8")
            self._seal(new)
            self.root.mkdir(mode=0o755, parents=True, exist_ok=True)
            if target.exists():
                os.rename(target, old)
            os.rename(new, target)
        finally:
            shutil.rmtree(new, ignore_errors=True)
            shutil.rmtree(old, ignore_errors=True)
        return self._describe(target)

    def remove(self, name: str) -> None:
        target = self.path(name)
        if not target.is_dir() or target.is_symlink():
            raise SkillError(f"there is no site skill {name}")
        self.staging.mkdir(mode=0o700, parents=True, exist_ok=True)
        gone = self.staging / f"gone-{name}"
        shutil.rmtree(gone, ignore_errors=True)
        os.rename(target, gone)  # out of dsh's sight at once, then deleted
        shutil.rmtree(gone)

    # -- internals -----------------------------------------------------------

    @staticmethod
    def _check_skill_file(name: str, text: str, where: Path) -> str:
        fields = frontmatter(text)
        if fields is None:
            raise SkillError(f"{where} has no frontmatter: it must start with a '---' line, then name: and description:")
        if fields.get("name") != name:
            raise SkillError(f"{where} names the skill {fields.get('name')!r}; it must be {name!r}, the name it is added as")
        if not fields.get("description"):
            raise SkillError(f"{where} has no description: dsh shows the model only skills that say what they are for")
        return fields["description"]

    @staticmethod
    def _problems(directory: Path) -> list[str]:
        """What may not be in a skill: links but those link_problem() allows, and anything
        that is not a directory or a regular file (devices and sockets are no knowledge)."""
        base = Path(os.path.realpath(directory))
        problems = []
        for top, dirs, files in os.walk(directory):  # does not descend into linked directories
            dirs[:] = [d for d in dirs if d not in SKIPPED]
            for entry in [*dirs, *files]:
                path = Path(top, entry)
                mode = path.lstat().st_mode
                if stat.S_ISLNK(mode):
                    if why := link_problem(path, base):
                        problems.append(why)
                elif not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
                    problems.append(f"{path} is not a regular file")
        return problems

    @staticmethod
    def _relink(source: Path, copy: Path) -> None:
        """Point the copy's links within the skill at the copy: as relative links, which
        absolute ones into the source, or relative ones naming its directory, are not."""
        for top, dirs, files in os.walk(copy):
            for entry in [*dirs, *files]:
                link = Path(top, entry)
                if not link.is_symlink():
                    continue
                named = pointee(source / link.relative_to(copy))
                if not _inside(named, source):
                    continue  # absolute, to root's files: kept as it is
                relative = os.path.relpath(copy / named.relative_to(source), link.parent)
                if os.readlink(link) != relative:
                    link.unlink()
                    os.symlink(relative, link)

    @staticmethod
    def _entries(directory: Path) -> list[str]:
        return [e.name + ("/" if e.is_dir() else "") for e in sorted(directory.iterdir()) if e.name != SKILL_FILE]

    @staticmethod
    def _seal(directory: Path) -> None:
        """Root-owned, readable by everyone, writable by no one else; executables stay executable."""
        as_root = os.geteuid() == 0
        for top, dirs, files in os.walk(directory):
            for path in [Path(top), *(Path(top, f) for f in files), *(Path(top, d) for d in dirs)]:
                if path.is_symlink():  # never through a link: it may name a system file
                    if as_root:
                        os.lchown(path, 0, 0)
                    continue
                if path != Path(top) and path.is_dir():
                    continue  # a directory is sealed as its own top
                if as_root:
                    os.chown(path, 0, 0)
                mode = path.stat().st_mode
                os.chmod(path, 0o755 if path.is_dir() or mode & 0o111 else 0o644)

    def _describe(self, directory: Path) -> Skill:
        files = size = 0
        for top, _dirs, names in os.walk(directory):
            for n in names:
                files += 1
                size += Path(top, n).lstat().st_size
        skill_file = directory / SKILL_FILE
        try:
            description = self._check_skill_file(directory.name, skill_file.read_text(encoding="utf-8", errors="replace"), skill_file)
            if problems := self._problems(directory):
                return Skill(directory.name, f"invalid: {problems[0]}", files, size, valid=False)
            return Skill(directory.name, description, files, size)
        except FileNotFoundError:
            return Skill(directory.name, f"invalid: no {SKILL_FILE}", files, size, valid=False)
        except SkillError as e:
            return Skill(directory.name, f"invalid: {e}", files, size, valid=False)
