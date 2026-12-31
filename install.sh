#!/bin/sh
# Install (or upgrade) mu-dsh from this source tree. Safe to re-run.
#
#   sudo ./install.sh                     install or upgrade
#   sudo ./install.sh --uninstall         remove /opt/mu-dsh, the command and the units
#                                         (keeps users, /etc/opt/mu-dsh and /var/opt/mu-dsh)
#   sudo ./install.sh --uninstall --purge also delete the Unix accounts mu-dsh created, with
#                                         their homes, and the ~/.dsh of accounts it added;
#                                         and /etc/opt/mu-dsh and /var/opt/mu-dsh
#
# mu-dsh keeps to /opt/mu-dsh (what this script copies), /etc/opt/mu-dsh (the
# configuration) and /var/opt/mu-dsh (everything written afterwards), plus its
# two systemd units and the command /usr/local/sbin/mu-dsh, a link into /opt/mu-dsh.
#
# Requires: python3 >= 3.11 on PATH, systemd, shadow-utils. Node.js (>= 23.6)
# and npm are named by absolute path in /etc/opt/mu-dsh/config.toml.
set -eu

PREFIX=/opt/mu-dsh
ETC=/etc/opt/mu-dsh
VAR=/var/opt/mu-dsh
COMMAND=/usr/local/sbin/mu-dsh
UNITS=/etc/systemd/system
SVC_USER=mu-dsh
SRC=$(cd "$(dirname "$0")" && pwd)

die() { echo "install.sh: $*" >&2; exit 1; }
say() { echo "==> $*"; }

[ "$(id -u)" -eq 0 ] || die "must run as root"

uninstall() {
    purge=$1
    if [ "$purge" = yes ] && [ -x "$PREFIX/bin/mu-dsh" ]; then
        # Do this while the service still runs: delete the accounts mu-dsh created,
        # and only stop serving the existing ones it added (deleting their ~/.dsh).
        for user in $("$PREFIX/bin/mu-dsh" user list --names --created 2>/dev/null); do
            "$PREFIX/bin/mu-dsh" user delete "$user" || echo "install.sh: could not delete $user" >&2
        done
        for user in $("$PREFIX/bin/mu-dsh" user list --names --added 2>/dev/null); do
            "$PREFIX/bin/mu-dsh" user remove "$user" || echo "install.sh: could not remove $user" >&2
        done
    fi
    if command -v systemctl >/dev/null; then
        systemctl disable --now mu-dsh.service mu-dsh-gateway.service 2>/dev/null || true
    fi
    rm -f "$UNITS/mu-dsh.service" "$UNITS/mu-dsh-gateway.service"
    [ "$(readlink "$COMMAND" 2>/dev/null)" = "$PREFIX/bin/mu-dsh" ] && rm -f "$COMMAND"
    rm -rf "$PREFIX"
    if [ "$purge" = yes ]; then
        rm -rf "$ETC" "$VAR"
        userdel "$SVC_USER" 2>/dev/null || true
        say "purged managed users, configuration, and state"
    fi
    command -v systemctl >/dev/null && systemctl daemon-reload || true
    say "mu-dsh uninstalled"
}

case "${1:-}" in
    --uninstall)
        uninstall "$([ "${2:-}" = --purge ] && echo yes || echo no)"
        exit 0
        ;;
    "") ;;
    *) die "unknown option $1" ;;
esac

# --- prerequisites -----------------------------------------------------------
command -v python3 >/dev/null || die "python3 not found on PATH"
python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' || die "python3 >= 3.11 required"
command -v systemctl >/dev/null || die "systemd is required"
for tool in useradd userdel pkill pgrep; do
    command -v "$tool" >/dev/null || die "$tool not found"
done
# The dsh plugins are git submodules, each committing its built lib/.
for dir in "$SRC"/plugins/*/; do
    [ -d "$dir" ] || continue
    [ -f "${dir}package.json" ] && [ -d "${dir}lib" ] \
        || die "${dir#"$SRC"/} is not checked out; run: git submodule update --init --recursive"
done

# --- service account ---------------------------------------------------------
if ! id "$SVC_USER" >/dev/null 2>&1; then
    say "creating system user $SVC_USER"
    useradd --system --user-group --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin "$SVC_USER"
fi

# --- code: /opt/mu-dsh -----------------------------------------------------------
say "installing code into $PREFIX"
install -d -m 0755 "$PREFIX" "$PREFIX/gateway"
rm -rf "$PREFIX/bin" "$PREFIX/control" "$PREFIX/gateway/src" "$PREFIX/plugins" "$PREFIX/skills"
cp -R "$SRC/control" "$PREFIX/control"
cp -R "$SRC/gateway/src" "$PREFIX/gateway/src"
cp "$SRC/gateway/package.json" "$PREFIX/gateway/package.json"
# The dsh plugins, as built: package.json and lib/ of each. The daemon copies
# them next to dsh, and the defaults bundle mounts every one.
install -d -m 0755 "$PREFIX/plugins"
for dir in "$SRC"/plugins/*/; do
    [ -d "$dir" ] || continue
    target="$PREFIX/plugins/$(basename "$dir")"
    install -d -m 0755 "$target"
    cp "${dir}package.json" "$target/package.json"
    cp -R "${dir}lib" "$target/lib"
done
# The skills mu-dsh ships; the daemon lists those that apply (generate-image
# while there is a ChatGPT sign-in) in every user's dsh.
cp -R "$SRC/skills" "$PREFIX/skills"
cp "$SRC/README.md" "$PREFIX/README.md" 2>/dev/null || true
install -d -m 0755 "$PREFIX/bin"
cat > "$PREFIX/bin/mu-dsh" <<EOF
#!/bin/sh
# mu-dsh command line (installed by install.sh)
exec python3 -I -c 'import sys; sys.path.insert(0, "$PREFIX"); from control.cli import main; sys.exit(main())' "\$@"
EOF
find "$PREFIX/control" -name __pycache__ -prune -exec rm -rf {} +
chown -R root:root "$PREFIX"
chmod -R u=rwX,go=rX "$PREFIX"
chmod 0755 "$PREFIX/bin/mu-dsh"
install -d -m 0755 "$(dirname "$COMMAND")"
ln -sfn "$PREFIX/bin/mu-dsh" "$COMMAND"

# --- configuration: /etc/opt/mu-dsh -------------------------------------------------
install -d -m 0755 "$ETC"
if [ ! -e "$ETC/config.toml" ]; then
    install -m 0600 "$SRC/packaging/config.example.toml" "$ETC/config.toml"
    say "wrote $ETC/config.toml from the example; edit it before starting"
    FRESH_CONFIG=yes
else
    FRESH_CONFIG=no
fi

# --- state: /var/opt/mu-dsh ------------------------------------------------------
# Traversable, so users' dsh can read the dsh installs and the gateway reach its own directory.
install -d -m 0755 "$VAR"
install -d -m 0700 "$VAR/state" "$VAR/cache"
# Site skills (mu-dsh skill add): readable by every user's dsh, which lists them.
install -d -m 0755 "$VAR/skills"
# The gateway's own state (the shared ChatGPT sign-in, which its relay refreshes).
install -d -m 0700 -o "$SVC_USER" -g "$SVC_USER" "$VAR/gateway"

# --- systemd -------------------------------------------------------------------
install -m 0644 "$SRC/packaging/mu-dsh.service" "$UNITS/mu-dsh.service"
install -m 0644 "$SRC/packaging/mu-dsh-gateway.service" "$UNITS/mu-dsh-gateway.service"
systemctl daemon-reload

say "installed"
if [ "$FRESH_CONFIG" = yes ]; then
    cat <<EOF

Next steps:
  1. sudoedit $ETC/config.toml   # [runtime] node and npm, public URL, the inference service
  2. sudo systemctl enable --now mu-dsh   # first start installs dsh from npm
  3. sudo mu-dsh user create <name>   # a new user (or: user add <existing account>)
EOF
elif systemctl is-active --quiet mu-dsh.service; then
    echo "mu-dsh is running; apply the upgrade with: sudo systemctl restart mu-dsh"
fi
