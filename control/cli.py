"""mu-dsh command line: parses arguments and calls the services built in wiring.py."""

from __future__ import annotations

import argparse
import getpass
import logging
import os
import sys
import time
from pathlib import Path

from control import controlserver, passwords
from control.accounts import AccountError, check_name
from control.codexauth import CodexAuthError
from control.config import ConfigError
from control.dshinstall import InstallError, check_node, check_npm
from control.passwords import PasswordError
from control.paths import Paths
from control.provision import ProvisionError
from control.skills import SkillError
from control.users import UserError
from control.wiring import Services, build_daemon, build_services
from control.workspace import RECOVER, RESET, RESTART


def _read_password(args) -> str:
    if args.password_stdin:
        password = sys.stdin.readline().rstrip("\n")
    else:
        password = getpass.getpass("Password: ")
        if getpass.getpass("Repeat password: ") != password:
            raise UserError("passwords do not match")
    passwords.check(password)
    return password


def cmd_serve(s: Services, args) -> int:
    return build_daemon(s).run()


def cmd_gateway(s: Services, args) -> int:
    """The gateway unit's ExecStart, as the gateway's user: run it on the node
    config.toml names, which the daemon publishes in gateway.json."""
    while not (state := s.state_file.read() or {}).get("node"):
        time.sleep(0.5)
    node = state["node"]
    os.execv(node, [node, str(s.paths.gateway_src / "main.ts")])


def cmd_install_dsh(s: Services, args) -> int:
    cfg = s.config_file.load()
    s.installer.ensure(cfg.dsh, cfg.runtime)
    return 0


def cmd_check_config(s: Services, args) -> int:
    cfg = s.config_file.load()
    node_version = check_node(cfg.runtime.node)
    check_npm(cfg.runtime.npm)
    reach = ", ".join(cfg.gateway.public_urls) or "any of this host's addresses"
    print(f"{s.config_file.path}: OK (reached at {reach}, dsh {cfg.dsh.version})")
    if cfg.llm:
        print(f"  [llm] {cfg.llm.provider_id}: {len(cfg.llm.models)} model(s) at {cfg.llm.base_url}")
    if cfg.codex:
        print(f"  [codex] {cfg.codex.provider_id}: the installed dsh's Codex models, or [[codex.models]]")
    print("  default model: {} / {}".format(*cfg.default_provider))
    print(f"  node {node_version}: {cfg.runtime.node}; npm: {cfg.runtime.npm}")
    if cfg.codex and not s.codex.signed_in():
        print("  [codex] is set but mu-dsh is not signed in to ChatGPT: run `mu-dsh codex login`")
    return 0


def cmd_codex(s: Services, args) -> int:
    cfg = s.config_file.load()
    if args.codex_command == "status":
        print(f"[codex] in {s.config_file.path}: {'set' if cfg.codex else 'not set; users see no Codex models'}")
    check_node(cfg.runtime.node)
    status = s.codex.run(args.codex_command, cfg.runtime.node)
    if args.codex_command == "login" and status == 0:
        print("  image generation is on: every user's dsh lists the generate-image skill (their dsh restarts once)")
        if not cfg.codex:
            print(f"  add a [codex] table to {s.config_file.path} and reload to offer its models to users too")
    elif args.codex_command == "logout" and status == 0:
        print("  image generation is off: the generate-image skill goes (every user's dsh restarts once)")
    elif args.codex_command == "status":
        print(f"image generation: {'on' if s.codex.signed_in() else 'off until `mu-dsh codex login`'}")
    return status


def _where(cfg, user) -> None:
    print(f"  dsh port {user.port}; signs in at {cfg.gateway.public_url}/u/{user.name}/")
    for other in cfg.gateway.public_urls[1:]:
        print(f"  or at {other}/u/{user.name}/")
    if not cfg.gateway.public_url:
        print("  (no public_url set: users open http://<this host>:<gateway port>/)")


def cmd_user_create(s: Services, args) -> int:
    cfg = s.config_file.load()
    check_name(args.name)
    user = s.admin.create(args.name, _read_password(args), cfg.dsh.port_base)
    print(f"created {user.name}: a new Unix account, without a password; the password you set is for the web sign-in")
    _where(cfg, user)
    return 0


def cmd_user_add(s: Services, args) -> int:
    cfg = s.config_file.load()
    s.accounts.check_adoptable(args.name, args.allow_privileged)  # before asking for a password
    user = s.admin.add(args.name, _read_password(args), cfg.dsh.port_base, args.allow_privileged)
    print(f"added {user.name}'s existing Unix account; mu-dsh now owns its ~/.dsh")
    print("  the password you set is for the web sign-in; the account's own login is unchanged")
    _where(cfg, user)
    return 0


def cmd_user_delete(s: Services, args) -> int:
    s.admin.delete(args.name)
    print(f"deleted {args.name}: their dsh is stopped, and the Unix account is gone with its home directory")
    return 0


def cmd_user_remove(s: Services, args) -> int:
    s.admin.remove(args.name)
    print(f"removed {args.name}: their dsh is stopped and ~/.dsh deleted; the Unix account and the rest of its home stay")
    return 0


def cmd_user_passwd(s: Services, args) -> int:
    s.admin.set_password(args.name, _read_password(args))
    print(f"web sign-in password changed for {args.name}")
    return 0


def cmd_user_enable(s: Services, args) -> int:
    s.admin.set_enabled(args.name, args.enable)
    print(f"{'enabled' if args.enable else 'disabled'} {args.name}")
    return 0


def cmd_user_rotate_key(s: Services, args) -> int:
    s.admin.rotate_llm_key(args.name)
    print(f"new relay key issued for {args.name}; their dsh restarts to pick it up")
    return 0


def _workspace(s: Services, name: str, action: str) -> None:
    reply = controlserver.ask(s.paths.control_socket, {"op": "workspace", "user": name, "action": action})
    if not reply.get("ok"):
        raise UserError(reply.get("error") or "the service refused the request")


def cmd_user_restart(s: Services, args) -> int:
    _workspace(s, args.name, RECOVER if args.recovery else RESTART)
    mode = "in recovery mode (without their own settings and plugins)" if args.recovery else "normally"
    print(f"restarting {args.name}'s dsh {mode}")
    return 0


def cmd_user_reset_settings(s: Services, args) -> int:
    _workspace(s, args.name, RESET)
    print(f"set {args.name}'s web profile settings aside (cordis.patch.yml.bak-*) and restarted their dsh")
    return 0


def cmd_user_list(s: Services, args) -> int:
    users = {n: u for n, u in s.users.load().items() if args.kind is None or u.owned == (args.kind == "created")}
    if args.names:
        for name in sorted(users):
            print(name)
        return 0
    live = (s.state_file.read() or {}).get("users", {})
    rows = [("NAME", "ACCOUNT", "PORT", "ENABLED", "STATUS")]
    for name, u in sorted(users.items()):
        info = live.get(name, {})
        status = "up" if info.get("up") else ("disabled" if not u.enabled else info.get("error") or "down")
        status = status.splitlines()[0] if status else status
        if info.get("mode") == "recovery":
            status += " (recovery mode)"
        rows.append((name, "created" if u.owned else "added", str(u.port), "yes" if u.enabled else "no", status))
    widths = [max(len(r[i]) for r in rows) for i in range(4)]
    for r in rows:
        print("  ".join(c.ljust(w) for c, w in zip(r, widths)) + "  " + r[4])
    return 0


def _size(n: int) -> str:
    for unit in ("B", "KiB", "MiB", "GiB"):
        if n < 1024 or unit == "GiB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return str(n)


def cmd_skill_add(s: Services, args) -> int:
    replacing = s.skills.path(args.name).exists()
    skill = s.skills.add(args.name, Path(args.source), args.description)
    print(f"{'replaced' if replacing else 'added'} site skill {skill.name}: {skill.files} files, {_size(skill.size)}"
          f" in {s.skills.path(skill.name)}")
    print("  every user's dsh lists it in new sessions; anyone on this host can read it")
    return 0


def cmd_skill_list(s: Services, args) -> int:
    skills = s.skills.list()
    if not skills:
        print(f"no site skills in {s.skills.root}")
        return 0
    rows = [("NAME", "FILES", "SIZE", "DESCRIPTION")]
    # What is wrong with an invalid one is shown in full.
    rows += [(k.name, str(k.files), _size(k.size), k.description.splitlines()[0][: 100 if k.valid else None]) for k in skills]
    widths = [max(len(r[i]) for r in rows) for i in range(3)]
    for r in rows:
        print("  ".join(c.ljust(w) for c, w in zip(r, widths)) + "  " + r[3])
    return 0 if all(k.valid for k in skills) else 1


def cmd_skill_remove(s: Services, args) -> int:
    s.skills.remove(args.name)
    print(f"removed site skill {args.name}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="mu-dsh", description="Multi-user DeepSeek Harness service")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("serve", help="run the service (systemd ExecStart)").set_defaults(func=cmd_serve)
    sub.add_parser("gateway", help="run the gateway (its systemd ExecStart, as the gateway's user)").set_defaults(
        func=cmd_gateway
    )
    sub.add_parser("install-dsh", help="install the pinned dsh version if missing").set_defaults(func=cmd_install_dsh)
    sub.add_parser("check-config", help="validate config.toml").set_defaults(func=cmd_check_config)

    user = sub.add_parser("user", help="manage users").add_subparsers(dest="user_command", required=True)
    create = user.add_parser("create", help="create a user: a new Unix account (without a password) and a web password")
    create.add_argument("name")
    create.add_argument("--password-stdin", action="store_true", help="read the web password from one line of stdin")
    create.set_defaults(func=cmd_user_create)

    add = user.add_parser("add", help="serve an existing Unix account (one without ~/.dsh); sets a web password")
    add.add_argument("name")
    add.add_argument("--password-stdin", action="store_true", help="read the web password from one line of stdin")
    add.add_argument("--allow-privileged", action="store_true", help="add it even if it is in a root-equivalent group")
    add.set_defaults(func=cmd_user_add)

    delete = user.add_parser("delete", help="stop serving a created user and delete their Unix account and home")
    delete.add_argument("name")
    delete.set_defaults(func=cmd_user_delete)

    remove = user.add_parser("remove", help="stop serving an added user and delete their ~/.dsh; the account stays")
    remove.add_argument("name")
    remove.set_defaults(func=cmd_user_remove)

    pw = user.add_parser("passwd", help="set a user's web sign-in password")
    pw.add_argument("name")
    pw.add_argument("--password-stdin", action="store_true")
    pw.set_defaults(func=cmd_user_passwd)

    for verb, enable in (("enable", True), ("disable", False)):
        e = user.add_parser(verb, help=f"{verb} a user's dsh")
        e.add_argument("name")
        e.set_defaults(func=cmd_user_enable, enable=enable)

    rk = user.add_parser("rotate-key", help="issue a new relay key")
    rk.add_argument("name")
    rk.set_defaults(func=cmd_user_rotate_key)

    rs = user.add_parser("restart", help="restart a user's dsh now (also leaves recovery mode)")
    rs.add_argument("name")
    rs.add_argument("--recovery", action="store_true", help="start without the user's own settings, plugins and ~/.env")
    rs.set_defaults(func=cmd_user_restart)

    rset = user.add_parser("reset-settings", help="set a user's dsh settings aside (kept as a backup) and restart")
    rset.add_argument("name")
    rset.set_defaults(func=cmd_user_reset_settings)

    ls = user.add_parser("list", help="list managed users")
    ls.add_argument("--names", action="store_true", help="print only user names, one per line")
    kinds = ls.add_mutually_exclusive_group()
    kinds.add_argument("--created", dest="kind", action="store_const", const="created", help="only users mu-dsh created")
    kinds.add_argument("--added", dest="kind", action="store_const", const="added", help="only existing accounts it added")
    ls.set_defaults(func=cmd_user_list, kind=None)

    skill = sub.add_parser("skill", help="site skills: knowledge and scripts every user's dsh can use").add_subparsers(
        dest="skill_command", required=True
    )
    sa = skill.add_parser("add", help="copy a directory in as a site skill (again: replace it)")
    sa.add_argument("name", help="the skill's name, like company-kb")
    sa.add_argument("source", help="the directory: its own SKILL.md, or --description, says what it is for")
    sa.add_argument("--description", help="what it is and when to use it; writes a SKILL.md for a directory without one")
    sa.set_defaults(func=cmd_skill_add)
    skill.add_parser("list", help="list the site skills").set_defaults(func=cmd_skill_list)
    sr = skill.add_parser("remove", help="delete a site skill")
    sr.add_argument("name")
    sr.set_defaults(func=cmd_skill_remove)

    codex = sub.add_parser("codex", help="the ChatGPT sign-in every user's Codex models share").add_subparsers(
        dest="codex_command", required=True
    )
    for verb, help_text in (
        ("login", "sign in with a device code (replaces the current sign-in)"),
        ("status", "show whose sign-in it is and until when its token is good"),
        ("logout", "forget the sign-in"),
    ):
        codex.add_parser(verb, help=f"{help_text}; runs as the gateway's user").set_defaults(func=cmd_codex)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    try:
        return args.func(build_services(Paths.from_env()), args)
    except (
        UserError, AccountError, PasswordError, ConfigError, InstallError, ProvisionError, CodexAuthError,
        SkillError, ConnectionError, TimeoutError,
    ) as e:
        print(f"mu-dsh: {e}", file=sys.stderr)
        return 1
    except PermissionError as e:
        print(f"mu-dsh: {e} (run as root?)", file=sys.stderr)
        return 1
