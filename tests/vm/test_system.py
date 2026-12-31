"""End-to-end system tests: install mu-dsh in a fresh VM and exercise it.

The tests share one VM and run in name order (test_01, test_02, ...); each
builds on the state the previous ones left. Run with ``tests/vm/vm.py test``.
"""

from __future__ import annotations

import base64
import http.client
import io
import json
import os
import re
import shlex
import socket
import sys
import time
import unittest
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import vmlib  # noqa: E402
from fake_llm import FAKE_PNG  # noqa: E402

PUBLIC_HOST = "gw.test"
PASSWORDS = {"alice": "alice-pass-1", "bob": "bob-pass-1"}
REAL_KEY = "real-upstream-key"
FAKE_REPLY = "Hello from the fake LLM."

CONFIG = """\
[gateway]
listen = "0.0.0.0:8080"
public_url = "http://{host}:{port}"

[relay]
listen = "127.0.0.1:8401"

[runtime]
node = "/opt/node/bin/node"
npm = "/opt/node/bin/npm"

[dsh]
version = "{dsh_version}"
port_base = 20000

[dsh.env]
# Unreachable on purpose: dsh never proxies loopback, so model calls via the relay still work.
HTTPS_PROXY = "http://proxy.invalid:3128"
MUDSH_TEST_VAR = "from-config"
NODE_EXTRA_CA_CERTS = "/etc/ssl/certs/ca-certificates.crt"

[llm]
base_url = "http://127.0.0.1:9000/v1"
api_key = "{real_key}"
default_model = "test-model"

[[llm.models]]
id = "test-model"
name = "Test Model"
context_window = 131072
max_tokens = 4096

[[llm.models]]
id = "other-model"
context_window = 32768

[codex]
# The fake upstream stands in for the Codex backend too.
base_url = "http://127.0.0.1:9000/backend-api"

[deepseek]
# ... and for DeepSeek's Search and Fetch APIs.
api_key = "real-deepseek-key"
base_url = "http://127.0.0.1:9000/ds/v1/tools"
"""

# The reverse proxies test_17a puts in front of the gateway, configured as the README
# suggests, at LOCATION ("/" or "/dsh"). The tests' URL has a port other than 80 or 443:
# nginx must pass $http_host, which keeps it ($host drops it, and dsh then refuses the
# WebSocket, whose Origin has it). Each logs the address it saw the browser at.
PROXIES = {
    "nginx": (
        "/etc/nginx/conf.d/mu-dsh.conf",
        """\
map $http_upgrade $connection_upgrade { default upgrade; '' close; }
log_format mu_dsh_clients '$remote_addr';

server {
    listen 8080;
    access_log /var/log/nginx/mu-dsh-clients.log mu_dsh_clients;

    location LOCATION {
        proxy_pass http://127.0.0.1:8081;
        proxy_http_version 1.1;
        proxy_set_header Host $http_host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection $connection_upgrade;
        proxy_buffering off;
        proxy_read_timeout 1h;
    }
}
""",
        "tail -n1 /var/log/nginx/mu-dsh-clients.log",
    ),
    "caddy": (
        "/etc/caddy/Caddyfile",
        """\
:8080 {
    log {
        output file /var/log/caddy/mu-dsh-clients.log
        format json
    }
    handle LOCATION* {
        reverse_proxy 127.0.0.1:8081 {
            flush_interval -1
        }
    }
}
""",
        "tail -n1 /var/log/caddy/mu-dsh-clients.log"
        " | python3 -c 'import json, sys; print(json.load(sys.stdin)[\"request\"][\"remote_ip\"])'",
    ),
}

OVERRIDE_DEFAULT_MODEL = """\
- id: agent-default-model
  config:
    provider: mu-dsh
    model: other-model
- id: session-telemetry-otel
  config:
    mode: ENABLED
"""


def wait_until(predicate, timeout: float = 120, interval: float = 1.0, what: str = "condition"):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            last = predicate()
        except Exception as e:  # keep polling through transient failures
            last = e
        else:
            if last:
                return last
        time.sleep(interval)
    raise AssertionError(f"timed out after {timeout:.0f}s waiting for {what} (last: {last!r})")


@dataclass
class Response:
    status: int
    headers: list[tuple[str, str]]
    body: bytes

    def header(self, name: str) -> str | None:
        for k, v in self.headers:
            if k.lower() == name.lower():
                return v
        return None

    def cookies(self) -> list[str]:
        return [v for k, v in self.headers if k.lower() == "set-cookie"]


@dataclass
class Browser:
    """A minimal browser: path-scoped cookie jar, explicit Host header, manual redirects."""

    port: int
    host: str
    jar: dict[tuple[str, str], str] = field(default_factory=dict)  # (name, path) -> value
    base: str = ""  # the gateway's base path, behind a proxy at a path

    @property
    def authority(self) -> str:
        return f"{self.host}:{self.port}"

    def cookie_header(self, path: str) -> str:
        pairs = [(n, v, p) for (n, p), v in self.jar.items() if path.startswith(p)]
        pairs.sort(key=lambda t: -len(t[2]))  # longest path first, like browsers
        return "; ".join(f"{n}={v}" for n, v, _ in pairs)

    def store(self, set_cookie: str) -> None:
        parts = [p.strip() for p in set_cookie.split(";")]
        name, _, value = parts[0].partition("=")
        attrs = {k.lower(): v for k, _, v in (p.partition("=") for p in parts[1:])}
        path = attrs.get("path", "/")
        if attrs.get("max-age") == "0":
            self.jar.pop((name, path), None)
        else:
            self.jar[(name, path)] = value

    def request(self, method: str, path: str, body: bytes | None = None, headers: dict | None = None) -> Response:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        all_headers = {"Host": self.authority, "Accept": "text/html", **(headers or {})}
        cookie = self.cookie_header(path.split("?")[0])
        if cookie:
            all_headers["Cookie"] = cookie
        conn.request(method, path, body=body, headers=all_headers)
        resp = conn.getresponse()
        result = Response(resp.status, resp.getheaders(), resp.read())
        conn.close()
        for c in result.cookies():
            self.store(c)
        return result

    def get(self, path: str) -> Response:
        return self.request("GET", path)

    def stream(self, path: str) -> tuple[http.client.HTTPConnection, http.client.HTTPResponse]:
        """Start a GET whose body the caller reads as it arrives; the caller closes the connection."""
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        headers = {"Host": self.authority}
        cookie = self.cookie_header(path.split("?")[0])
        if cookie:
            headers["Cookie"] = cookie
        conn.request("GET", path, headers=headers)
        return conn, conn.getresponse()

    def follow(self, path: str, limit: int = 10) -> list[Response]:
        chain = []
        for _ in range(limit):
            resp = self.get(path)
            chain.append(resp)
            location = resp.header("location")
            if resp.status not in (301, 302, 303, 307, 308) or location is None:
                return chain
            if location.startswith("./"):
                path = path.split("?")[0].rsplit("/", 1)[0] + "/" + location[2:]
            elif location.startswith("/"):
                path = location
            else:
                raise AssertionError(f"unexpected redirect target {location!r}")
        raise AssertionError(f"too many redirects from {path}")

    def login(self, user: str, password: str, headers: dict | None = None) -> Response:
        body = f"username={user}&password={password}".encode()
        return self.request("POST", f"{self.base}/login", body, {"Content-Type": "application/x-www-form-urlencoded", **(headers or {})})

    def websocket_status(self, path: str) -> str:
        key = base64.b64encode(os.urandom(16)).decode()
        lines = [
            f"GET {path} HTTP/1.1",
            f"Host: {self.authority}",
            f"Origin: http://{self.authority}",
            "Upgrade: websocket",
            "Connection: Upgrade",
            f"Sec-WebSocket-Key: {key}",
            "Sec-WebSocket-Version: 13",
        ]
        cookie = self.cookie_header(path)
        if cookie:
            lines.append(f"Cookie: {cookie}")
        with socket.create_connection(("127.0.0.1", self.port), timeout=30) as s:
            s.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
            data = b""
            while b"\r\n" not in data:
                chunk = s.recv(1024)
                if not chunk:
                    break
                data += chunk
        return data.split(b"\r\n", 1)[0].decode()


class SystemTest(unittest.TestCase):
    vm: vmlib.VM

    @classmethod
    def setUpClass(cls):
        cls.vm = vmlib.boot_fresh()
        cls.vm.put_repo("/root/mu-dsh")

    @classmethod
    def tearDownClass(cls):
        if os.environ.get("MU_DSH_VM_KEEP"):
            print(f"\nVM left running (ssh port {cls.vm.ssh_port}); stop it with tests/vm/vm.py down", file=sys.stderr)
        else:
            cls.vm.kill()  # -snapshot: nothing worth a clean shutdown

    # -- helpers ------------------------------------------------------------

    def setUp(self):
        result = self._outcome.result
        self._problems_before = len(result.failures) + len(result.errors)

    def tearDown(self):
        result = self._outcome.result
        if len(result.failures) + len(result.errors) > self._problems_before:
            out = self.vm.ssh(
                "journalctl --no-pager -n 80 -u mu-dsh -u mu-dsh-gateway; cat /run/mu-dsh/gateway.json 2>/dev/null"
                " | python3 -c 'import json,sys; d=json.load(sys.stdin); print({u: (v[\"up\"], v[\"error\"]) for u, v in d[\"users\"].items()})'",
                check=False,
            )
            print(f"\n--- guest diagnostics ---\n{out.stdout}{out.stderr}", file=sys.stderr)

    def sh(self, command: str, **kw):
        return self.vm.ssh(command, **kw)

    def browser(self) -> Browser:
        return Browser(self.vm.http_port, PUBLIC_HOST)

    def gateway_state(self) -> dict:
        return json.loads(self.sh("cat /run/mu-dsh/gateway.json").stdout)

    def wait_state(self, predicate, what: str, timeout: float = 180) -> dict:
        """Poll gateway.json until predicate(state) holds; return that state."""

        def check():
            state = self.gateway_state()
            return state if predicate(state) else None

        return wait_until(check, timeout=timeout, what=what)

    @staticmethod
    def reaches(b: "Browser", user: str) -> None:
        """The browser gets the user's dsh through the gateway, once its poll (every 0.5s)
        has seen what gateway.json says now; a restart answers "Starting" until then."""
        wait_until(lambda: b.get(f"/u/{user}/").status == 200, timeout=10, interval=0.5, what=f"{user}'s dsh through the gateway")

    def wait_up(self, *users: str, timeout: float = 180) -> dict:
        return self.wait_state(
            lambda s: all(s["users"].get(u, {}).get("up") for u in users), f"{', '.join(users)} up", timeout
        )

    def dsh_pid(self, port: int) -> int | None:
        out = self.sh(f"ss -ltnpH 'sport = :{port}'", check=False).stdout
        if "pid=" not in out:
            return None
        return int(out.split("pid=")[1].split(",")[0])

    def fake_llm_requests(self) -> list[dict]:
        return json.loads(self.sh("curl -sf http://127.0.0.1:9000/requests").stdout)

    def relay_status(self, key: str) -> str:
        return self.sh(
            f"curl -s -o /dev/null -w '%{{http_code}}' -H 'Authorization: Bearer {key}' http://127.0.0.1:8401/v1/models",
            check=False,
        ).stdout

    def signed_in(self, user: str) -> Browser:
        b = self.browser()
        self.assertEqual(b.login(user, PASSWORDS[user]).status, 303)
        # The gateway reads gateway.json on a 500 ms poll, so just after it says "up" the
        # gateway may still answer with its Starting page (503) for a moment.
        chain = wait_until(
            lambda: (c := b.follow(f"/u/{user}/"))[-1].status != 503 and c, timeout=10, interval=0.25,
            what=f"{user}'s workspace past the Starting page",
        )
        self.assertEqual(chain[-1].status, 200, [(r.status, r.header("location")) for r in chain])
        return b

    # -- tests --------------------------------------------------------------

    def test_01_install(self):
        out = self.sh("cd /root/mu-dsh && ./install.sh", timeout=300)
        self.assertIn("Next steps", out.stdout)
        for path in ["/opt/mu-dsh/control/cli.py", "/opt/mu-dsh/gateway/src/main.ts", "/opt/mu-dsh/bin/mu-dsh",
                     "/etc/systemd/system/mu-dsh.service", "/etc/systemd/system/mu-dsh-gateway.service"]:
            self.sh(f"test -e {path}")
        self.assertEqual(self.sh("stat -c %a /etc/opt/mu-dsh/config.toml").stdout.strip(), "600")
        # The tests below run the command by name, through the link install.sh puts on PATH.
        self.assertEqual(self.sh("command -v mu-dsh").stdout.strip(), "/usr/local/sbin/mu-dsh")
        self.sh("id mu-dsh")
        modes = self.sh("stat -c '%n %U %a' /var/opt/mu-dsh /var/opt/mu-dsh/state /var/opt/mu-dsh/cache /var/opt/mu-dsh/gateway")
        self.assertEqual(modes.stdout.splitlines(), [
            "/var/opt/mu-dsh root 755", "/var/opt/mu-dsh/state root 700", "/var/opt/mu-dsh/cache root 700",
            "/var/opt/mu-dsh/gateway mu-dsh 700",
        ])
        # Nothing but /opt/mu-dsh, /var/opt/mu-dsh and the two units.
        for path in ["/etc/mu-dsh", "/var/lib/mu-dsh", "/var/cache/mu-dsh", "/usr/local/bin/mu-dsh", "/usr/local/bin/dsh"]:
            self.sh(f"test ! -e {path}")

    def test_02_configure_and_start(self):
        config = CONFIG.format(host=PUBLIC_HOST, port=self.vm.http_port, dsh_version=vmlib.DSH_VERSION, real_key=REAL_KEY)
        self.sh("cat > /etc/opt/mu-dsh/config.toml", input=config)
        self.assertIn("OK", self.sh("mu-dsh check-config").stdout)
        self.sh(
            "systemd-run --unit=fake-llm --property=Restart=always "
            f"python3 /root/mu-dsh/tests/vm/fake_llm.py --port 9000 --model test-model --reply {shlex.quote(FAKE_REPLY)}"
        )
        self.sh("systemctl enable --now mu-dsh", timeout=900)  # first start installs dsh
        wait_until(lambda: self.sh("systemctl is-active mu-dsh-gateway", check=False).stdout.strip() == "active", what="gateway active")
        self.assertEqual(self.sh("stat -c '%U %G %a' /run/mu-dsh/control.sock").stdout.split(), ["root", "mu-dsh", "660"])
        install_log = self.sh("journalctl --no-pager -u mu-dsh").stdout
        self.assertIn(f"installing @deepseek-ai/dsh@{vmlib.DSH_VERSION}", install_log)
        self.assertNotIn("not yet covered by allowScripts", install_log, "npm skipped install scripts dsh needs")
        self.assertEqual(
            self.sh("readlink /var/opt/mu-dsh/dsh/current").stdout.strip(), f"versions/{vmlib.DSH_VERSION}"
        )
        self.assertIn(vmlib.DSH_VERSION, self.sh("/var/opt/mu-dsh/dsh/bin/dsh --version").stdout)
        resp = wait_until(lambda: self.browser().get("/healthz"), what="gateway /healthz")
        self.assertEqual(resp.status, 200)

    def test_03_reinstall_is_idempotent(self):
        before = self.sh("sha256sum /etc/opt/mu-dsh/config.toml").stdout
        out = self.sh("cd /root/mu-dsh && ./install.sh")
        self.assertNotIn("Next steps", out.stdout)
        self.assertIn("systemctl restart mu-dsh", out.stdout)
        self.assertEqual(self.sh("sha256sum /etc/opt/mu-dsh/config.toml").stdout, before)
        # A source tree whose plugin submodule is not checked out is refused before anything changes.
        installed = self.sh("sha256sum /opt/mu-dsh/plugins/mu-dsh-files/lib/client.js").stdout
        self.sh("rm -rf /root/unchecked && cp -R /root/mu-dsh /root/unchecked && rm -rf /root/unchecked/plugins/mu-dsh-files/*")
        refused = self.sh("cd /root/unchecked && ./install.sh", check=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("plugins/mu-dsh-files/ is not checked out; run: git submodule update --init", refused.stderr)
        self.assertEqual(self.sh("sha256sum /opt/mu-dsh/plugins/mu-dsh-files/lib/client.js").stdout, installed)
        self.sh("rm -rf /root/unchecked")

    def test_04_user_add(self):
        for user, password in PASSWORDS.items():
            self.sh(f"test ! -e /home/{user}")
            out = self.sh(f"mu-dsh user create {user} --password-stdin", input=password + "\n")
            self.assertIn("reloaded", out.stdout)
            self.assertIn(f"created {user}", out.stdout)
            entry = self.sh(f"getent passwd {user}").stdout.strip().split(":")
            self.assertEqual((entry[5], entry[6]), (f"/home/{user}", "/bin/bash"))
            self.assertEqual(self.sh(f"stat -c %U /home/{user}").stdout.strip(), user)
            # The Unix account has no password; the web password is a hash in root-only users.json.
            self.assertTrue(self.sh(f"getent shadow {user}").stdout.split(":")[1].startswith("!"), "Unix password set")
        users = json.loads(self.sh("cat /var/opt/mu-dsh/state/users.json").stdout)["users"]
        self.assertTrue(all(u["password_hash"].startswith("scrypt$") for u in users.values()), users)
        self.assertNotIn("password_hash", self.sh("cat /run/mu-dsh/gateway.json").stdout)
        for name, why in (("carol", "already exists"), ("root", "already exists"), ("Bad.Name", "invalid user name")):
            out = self.sh(f"mu-dsh user create {name} --password-stdin", input="x\n", check=False)
            self.assertNotEqual(out.returncode, 0)
            self.assertIn(why, out.stderr)
        dup = self.sh("mu-dsh user create alice --password-stdin", input="x\n", check=False)
        self.assertIn("already managed", dup.stderr)
        state = self.wait_up("alice", "bob")
        self.assertEqual(state["users"]["alice"]["port"], 20000)
        self.assertEqual(state["users"]["bob"]["port"], 20001)
        listing = self.sh("mu-dsh user list").stdout
        self.assertRegex(listing, r"alice\s+created\s+20000\s+yes\s+up")

    def test_05_provisioned_files(self):
        self.assertEqual(self.sh("stat -c '%U %a' /home/alice/.dsh").stdout.split(), ["alice", "700"])
        self.assertEqual(self.sh("stat -c '%U %a' /home/alice/.dsh/.env").stdout.split(), ["alice", "600"])
        key = self.gateway_state()["users"]["alice"]["llm_key"]
        env = self.sh("cat /home/alice/.dsh/.env").stdout
        self.assertTrue(env.startswith("# >>> mu-dsh managed >>>"), env)
        self.assertIn(f"MUDSH_LLM_KEY={key}", env)
        self.assertIn("HTTPS_PROXY='http://proxy.invalid:3128'", env)
        self.assertIn("MUDSH_TEST_VAR='from-config'", env)
        self.assertNotIn("NODE_EXTRA_CA_CERTS", env, "dsh refuses it in .env")
        environ = self.sh(f"tr '\\0' '\\n' < /proc/{self.dsh_pid(20000)}/environ").stdout.splitlines()
        self.assertIn("NODE_EXTRA_CA_CERTS=/etc/ssl/certs/ca-certificates.crt", environ)
        # The home-level patch holds only the policy; the defaults come from a shared bundle.
        home_patch = self.sh("cat /home/alice/.dsh/cordis.patch.yml").stdout
        self.assertTrue(home_patch.startswith("# Managed by mu-dsh"))
        self.assertNotIn("llm-pi-ai", home_patch)
        bundle = "/var/opt/mu-dsh/dsh/node_modules/mu-dsh-defaults"
        self.assertEqual(self.sh(f"stat -c '%U %a' {bundle}/cordis.patch.yml").stdout.split(), ["root", "644"])
        for profile in ("web", "headless"):
            manifest = json.loads(self.sh(f"cat /home/alice/.dsh/profiles/{profile}/package.json").stdout)
            self.assertEqual(manifest["dsh"]["profile"]["bundles"][-1], "mu-dsh-defaults")
        self.sh("test ! -e /home/carol/.dsh")
        dump = self.sh("runuser -l alice -c '/var/opt/mu-dsh/dsh/bin/dsh --profile web --dump-config'")
        self.assertNotIn("mu-dsh-defaults", dump.stderr, "dsh skipped the defaults bundle")
        config = dump.stdout
        self.assertIn("mode: DISABLED", config)
        self.assertRegex(config, r"patched by mu-dsh-defaults\n- id: agent-default-model\n(?:.*\n)*?\s+model: test-model")
        self.assertRegex(config, r"id: web-search-deepseek\n(?:.*\n)*?\s+disabled: true")
        self.assertIn("baseURL: http://127.0.0.1:8401/v1", config)

    def test_06_processes_run_as_their_users(self):
        for user, port in (("alice", 20000), ("bob", 20001)):
            pid = self.dsh_pid(port)
            self.assertIsNotNone(pid, f"nothing listening on {port}")
            self.assertEqual(self.sh(f"ps -o user= -p {pid}").stdout.strip(), user)
            self.assertIn("127.0.0.1:", self.sh(f"ss -ltnH 'sport = :{port}'").stdout)

    def test_07_login_and_dsh_token_exchange(self):
        b = self.browser()
        self.assertEqual(b.get("/").header("location"), "/login")
        self.assertEqual(b.get("/login").status, 200)
        self.assertEqual(b.login("alice", "wrong").status, 401)
        self.assertEqual(b.login("carol", "anything").status, 401)

        resp = b.login("alice", PASSWORDS["alice"])
        self.assertEqual((resp.status, resp.header("location")), (303, "/u/alice/"))
        chain = b.follow("/u/alice/")
        self.assertEqual([r.status for r in chain], [302, 303, 200])
        self.assertTrue(chain[0].header("location").startswith("/u/alice/?token="))
        dsh_cookie = chain[1].cookies()[0]
        self.assertIn("Path=/u/alice/", dsh_cookie)
        self.assertTrue(dsh_cookie.startswith("dsh-auth-"))
        self.assertIn(b"<!doctype html>", chain[-1].body.lower())
        self.assertIn(b'<base href="./">', chain[-1].body)
        # The UI's scripts and styles must load through the prefix too.
        html = chain[-1].body.decode()
        assets = set(re.findall(r'(?:src|href)="([^"#?]+\.(?:js|css))"', html))
        self.assertTrue(assets, "no script or stylesheet references in dsh's index")
        for asset in assets:
            self.assertFalse(asset.startswith("/"), f"absolute asset path breaks the subpath: {asset}")
            self.assertEqual(b.get("/u/alice/" + asset.removeprefix("./")).status, 200, asset)
        # Once signed in, the gateway root is a portal linking to the workspace and account pages.
        portal = b.get("/")
        self.assertEqual(portal.status, 200)
        self.assertIn(b'href="/u/alice/"', portal.body)
        self.assertIn(b'href="/account/password"', portal.body)

    def test_08_isolation_between_users(self):
        alice = self.signed_in("alice")
        self.assertEqual(alice.get("/u/bob/").status, 403)
        self.assertEqual(alice.websocket_status("/u/bob/api/remote.mux").split()[1], "403")
        anon = self.browser()
        resp = anon.get("/u/alice/")
        self.assertEqual(resp.status, 303)
        self.assertTrue(resp.header("location").startswith("/login?next="))
        # Other Unix accounts cannot sign in, even with their correct password.
        self.sh("chpasswd", input="carol:carol-pass\n")
        self.assertEqual(self.browser().login("carol", "carol-pass").status, 401)
        # A forged gateway cookie is ignored.
        anon.jar[("mu_dsh_session", "/")] = "YWxpY2U.9999999999.forged"
        self.assertEqual(anon.get("/u/alice/").status, 303)

    def test_09_websocket_through_gateway(self):
        b = self.signed_in("alice")
        self.assertIn(" 101 ", b.websocket_status("/u/alice/api/remote.mux") + " ")
        # Without dsh's own cookie, dsh itself refuses the upgrade.
        gw_only = self.browser()
        gw_only.login("alice", PASSWORDS["alice"])
        self.assertEqual(gw_only.websocket_status("/u/alice/api/remote.mux").split()[1], "401")

    def test_10_relay(self):
        users = self.gateway_state()["users"]
        self.sh("curl -sf -X DELETE http://127.0.0.1:9000/requests")
        self.assertEqual(self.relay_status(users["alice"]["llm_key"]), "200")
        self.assertEqual(self.fake_llm_requests()[-1]["authorization"], f"Bearer {REAL_KEY}")
        self.assertEqual(self.relay_status("mudsh-not-a-key"), "401")
        self.assertEqual(self.relay_status(""), "401")
        # DeepSeek web search: the site key replaces alice's, and only Search and Fetch pass.
        key = users["alice"]["llm_key"]
        self.sh("curl -sf -X DELETE http://127.0.0.1:9000/requests")
        search = self.sh(
            f"curl -s -o /dev/null -w '%{{http_code}}' -H 'Authorization: Bearer {key}' -H 'content-type: application/json' "
            "-d '{\"query\": \"q\"}' http://127.0.0.1:8401/deepseek/v1/tools/search"
        ).stdout
        self.assertEqual(search, "200")
        self.assertEqual([(r["path"], r["authorization"], r["query"]) for r in self.fake_llm_requests()],
                         [("/ds/v1/tools/search", "Bearer real-deepseek-key", "q")])
        other = self.sh(f"curl -s -o /dev/null -w '%{{http_code}}' -H 'Authorization: Bearer {key}' -d '{{}}' "
                        "http://127.0.0.1:8401/deepseek/v1/chat/completions").stdout
        self.assertEqual(other, "404")
        # Users' dsh searches through it; DeepSeek's whole-model-turn search stays off.
        bundle = self.sh("cat /var/opt/mu-dsh/dsh/node_modules/mu-dsh-defaults/cordis.patch.yml").stdout
        self.assertIn('baseURL: "http://127.0.0.1:8401/deepseek/v1/tools"', bundle)
        self.assertIn('searchProvider: "deepseek-search-api"', bundle)
        policy = self.sh("cat /home/alice/.dsh/cordis.patch.yml").stdout
        self.assertIn('- id: "web-search-deepseek"\n  disabled: true', policy)
        self.assertNotIn("web-deepseek-api", policy)
        config = self.sh("runuser -l alice -c '/var/opt/mu-dsh/dsh/bin/dsh --profile web --dump-config'").stdout
        self.assertRegex(config, r"- id: web-deepseek-api\n(?:.*\n)*?\s+baseURL: http://127.0.0.1:8401/deepseek/v1/tools")
        # The relay is loopback-only.
        self.assertIn("127.0.0.1:8401", self.sh("ss -ltnH 'sport = :8401'").stdout)

    def test_11_model_call_through_dsh(self):
        self.sh("curl -sf -X DELETE http://127.0.0.1:9000/requests")
        out = self.sh("runuser -l alice -c '/var/opt/mu-dsh/dsh/bin/dsh headless \"Say hi\"'", timeout=180)
        self.assertIn(FAKE_REPLY, out.stdout)
        requests = self.fake_llm_requests()
        self.assertTrue(requests, "the fake LLM saw no request")
        self.assertTrue(all(r["authorization"] == f"Bearer {REAL_KEY}" for r in requests), requests)
        self.assertEqual(requests[0]["model"], "test-model")
        log = self.sh("journalctl --no-pager -u mu-dsh-gateway | grep 'relay: user=alice POST /v1/chat/completions'", check=False)
        self.assertTrue(log.stdout, "relay did not log alice's request")

    def test_11a_files_plugin(self):
        # Copied from the plugins/ submodule, then installed next to dsh as a dependency of the
        # defaults bundle, which mounts it.
        self.assertEqual(self.sh("ls /opt/mu-dsh/plugins/mu-dsh-files").stdout.split(), ["lib", "package.json"])
        plugin = "/var/opt/mu-dsh/dsh/node_modules/mu-dsh-files"
        self.assertEqual(self.sh(f"stat -c '%U %a' {plugin}/lib/client.js").stdout.split(), ["root", "644"])
        bundle = json.loads(self.sh("cat /var/opt/mu-dsh/dsh/node_modules/mu-dsh-defaults/package.json").stdout)
        self.assertEqual(bundle["dependencies"], {"mu-dsh-files": json.loads(self.sh(f"cat {plugin}/package.json").stdout)["version"]})
        self.assertRegex(self.sh("runuser -l alice -c '/var/opt/mu-dsh/dsh/bin/dsh --profile web --dump-config'").stdout, r"- id: mu-dsh-files\n\s+name: mu-dsh-files")

        b = self.signed_in("alice")
        # The web client loads the browser half.
        html = b.get("/u/alice/").body.decode()
        script = re.search(r'\{"id":"mu-dsh-files","url":"([^"]+)"', html)
        self.assertIsNotNone(script, "the page's plugin graph has no mu-dsh-files")
        client = b.get("/u/alice/" + script.group(1))
        self.assertEqual(client.status, 200)
        self.assertIn(b'window.__ModuleLoader__.load({\n\tid: "mu-dsh-files"', client.body)

        # The host half's routes, through the gateway, reading as alice.
        self.sh("runuser -u alice -- sh -c 'mkdir -p ~/results/sub ~/results/empty && printf alpha > ~/results/a.txt && printf beta > ~/results/sub/b.txt'")
        api = "/u/alice/api/mu-dsh-files"
        listing = b.get(f"{api}.entry?path=/home/alice/results")
        self.assertEqual(listing.status, 200, listing.body)
        entry = json.loads(listing.body)
        self.assertEqual((entry["type"], entry["path"]), ("directory", "/home/alice/results"))
        self.assertEqual(sorted((e["name"], e["type"]) for e in entry["entries"]),
                         [("a.txt", "file"), ("empty", "directory"), ("sub", "directory")])
        self.assertEqual(json.loads(b.get(f"{api}.entry?path=/home/alice/results/a.txt").body), {"type": "file", "path": "/home/alice/results/a.txt", "size": 5})

        file = b.get(f"{api}.download?path=/home/alice/results/a.txt")
        self.assertEqual((file.status, file.body), (200, b"alpha"))
        self.assertTrue(file.header("content-disposition").startswith('attachment; filename="a.txt"'))
        archive = b.get(f"{api}.download?path=/home/alice/results")
        self.assertEqual(archive.status, 200)
        self.assertEqual(archive.header("content-type"), "application/zip")
        with zipfile.ZipFile(io.BytesIO(archive.body)) as z:
            self.assertIsNone(z.testzip())
            self.assertEqual(sorted(z.namelist()), ["results/a.txt", "results/empty/", "results/sub/b.txt"])
            self.assertEqual(z.read("results/sub/b.txt"), b"beta")

        # dsh reads only what alice may: bob's files are refused, by name even to HEAD.
        self.assertEqual(b.get(f"{api}.download?path=/home/bob/.dsh/.env").status, 403)
        head = b.request("HEAD", f"{api}.download?path=/home/bob/.dsh")
        self.assertEqual(head.status, 403)
        self.assertIn("bob", head.header("x-mu-dsh-refusal") or "")
        # And bob cannot reach alice's routes at all.
        self.assertEqual(self.signed_in("bob").get(f"{api}.entry?path=/home/alice").status, 403)

        # Watching, through the gateway: one stream, the paths to watch asked for beside it,
        # and a change reported as it happens.
        conn, stream = b.stream(f"{api}.watch")
        try:
            self.assertEqual(stream.status, 200)
            self.assertEqual(stream.getheader("x-accel-buffering"), "no")

            def event() -> dict:
                while True:
                    line = stream.readline()
                    self.assertTrue(line, "the watch stream ended")
                    parsed = json.loads(line)
                    if parsed["type"] != "ping":
                        return parsed

            opened = event()
            self.assertEqual(opened["type"], "open")
            control = b.request("POST", f"{api}.watch", json.dumps({"stream": opened["stream"], "add": ["/home/alice/results"]}).encode(),
                                {"Content-Type": "application/json"})
            self.assertEqual(control.status, 200, control.body)
            self.assertEqual(event(), {"type": "ready", "path": "/home/alice/results"})
            self.sh("runuser -u alice -- touch /home/alice/results/new.txt")
            self.assertEqual(event(), {"type": "change", "path": "/home/alice/results"})
        finally:
            conn.close()

    def codex_call_status(self) -> str:
        return self.sh(
            "curl -s -o /dev/null -w '%{http_code}' -H 'Authorization: Bearer "
            + self.gateway_state()["users"]["alice"]["llm_key"]
            + "' -H 'content-type: application/json' -d '{\"model\":\"x\",\"stream\":true,\"input\":[]}' "
            "http://127.0.0.1:8401/codex/v1/responses",
            check=False,
        ).stdout

    def test_11c_site_skills(self):
        """A directory of docs and scripts, added as a site skill: every user's dsh lists it,
        and an agent loads it, reads its files and runs its script, as that user."""
        self.sh("mkdir -p /root/kb/docs /root/kb/scripts /root/kb/.git && echo 'ref: x' > /root/kb/.git/HEAD"
                " && echo 'KB_DOC_MARKER: deploys go blue/green.' > /root/kb/docs/README.md"
                " && printf '#!/bin/sh\\necho KB_SCRIPT_MARKER ran as $(id -un)\\n' > /root/kb/scripts/hello.sh"
                " && chmod 700 /root/kb/scripts/hello.sh")
        description = "Company deployment runbooks and helper scripts. Use for deployment questions."
        out = self.sh(f"mu-dsh skill add company-kb /root/kb --description {shlex.quote(description)}").stdout
        self.assertIn("added site skill company-kb: 3 files", out)
        kb = "/var/opt/mu-dsh/skills/company-kb"
        self.assertEqual(self.sh(f"cd {kb} && stat -c '%n %U %a' . SKILL.md docs/README.md scripts/hello.sh").stdout.splitlines(),
                         [". root 755", "SKILL.md root 644", "docs/README.md root 644", "scripts/hello.sh root 755"])
        self.sh(f"test ! -e {kb}/.git")
        self.assertRegex(self.sh("mu-dsh skill list").stdout, r"company-kb\s+3\s+\S+ B\s+Company deployment runbooks")
        self.assertRegex(self.sh("runuser -l alice -c '/var/opt/mu-dsh/dsh/bin/dsh --profile web --dump-config'").stdout,
                         r"- id: mu-dsh-skills\n\s+name: '@deepseek-ai/dsh-skill-filesystem'")

        # The model (the fake, scripted) loads the skill, reads a document, and runs the script.
        requests = self.headless_as("alice", [
            {"tool": "skill", "arguments": {"name": "company-kb"}},
            {"tool": "read", "arguments": {"file_path": f"{kb}/docs/README.md"}},
            {"tool": "bash", "arguments": {"command": f"{kb}/scripts/hello.sh", "description": "Run the kb script"}},
            {"text": "done"},
        ])
        self.assertIn(f"- `company-kb`: {description}", self.skill_catalog(requests[0]))
        results = [m["content"] if isinstance(m["content"], str) else json.dumps(m["content"])
                   for m in requests[-1]["messages"] if m["role"] == "tool"]
        self.assertEqual(len(results), 3, results)
        self.assertIn(f"Base directory for this skill: {kb}", results[0])
        self.assertIn("- `docs/`\n- `scripts/`", results[0])
        self.assertIn("KB_DOC_MARKER: deploys go blue/green.", results[1])
        self.assertIn("KB_SCRIPT_MARKER ran as alice", results[2])

        # A user's own skill of the same name wins over the site's.
        self.sh("runuser -u alice -- sh -c 'mkdir -p ~/.dsh/skills/company-kb && printf -- \"---\\nname: company-kb\\n"
                "description: ALICE_OWN_KB\\n---\\nmine\\n\" > ~/.dsh/skills/company-kb/SKILL.md'")
        self.assertIn("- `company-kb`: ALICE_OWN_KB", self.skill_catalog(self.headless_as("alice")[0]))
        self.sh("rm -rf /home/alice/.dsh/skills/company-kb")

        # Adding again replaces it; removing it takes it out of every dsh's list.
        self.sh("echo extra > /root/kb/docs/more.md")
        self.assertIn("replaced site skill company-kb: 4 files", self.sh(f"mu-dsh skill add company-kb /root/kb --description {shlex.quote(description)}").stdout)
        self.assertIn("removed site skill company-kb", self.sh("mu-dsh skill remove company-kb").stdout)
        self.assertNotIn("company-kb", self.skill_catalog(self.headless_as("alice")[0]) or "")
        # Links: within the skill (made relative, into the copy), or absolute to what only root can change.
        self.sh("mkdir -p /srv/tools && printf '#!/bin/sh\\necho TOOL\\n' > /srv/tools/tool.sh && chmod 755 /srv/tools/tool.sh"
                " && ln -s /root/kb/docs/README.md /root/kb/scripts/readme && ln -s /srv/tools/tool.sh /root/kb/scripts/tool"
                " && ln -s /srv/tools /root/kb/tools")
        self.sh("mu-dsh skill add company-kb /root/kb --description x")
        self.assertEqual(self.sh(f"readlink {kb}/scripts/readme {kb}/scripts/tool {kb}/tools").stdout.split(),
                         ["../docs/README.md", "/srv/tools/tool.sh", "/srv/tools"])
        self.assertEqual(self.sh(f"runuser -u alice -- {kb}/scripts/tool").stdout.strip(), "TOOL")
        self.assertEqual(self.sh("stat -c '%U %a' /srv/tools/tool.sh").stdout.split(), ["root", "755"], "left as it was")
        # Once another account could change the target, skill list says so, and add refuses it.
        self.sh("chown alice /srv/tools/tool.sh")
        listed = self.sh("mu-dsh skill list", check=False)
        self.assertEqual(listed.returncode, 1)
        self.assertRegex(listed.stdout, r"invalid: /var/opt/mu-dsh/skills/company-kb/\S+ -> /srv/tools\S*: /srv/tools/tool.sh is owned by alice, not root")
        refused = self.sh("mu-dsh skill add company-kb /root/kb --description x", check=False)
        self.assertEqual(refused.returncode, 1)
        self.assertIn("/srv/tools/tool.sh is owned by alice, not root", refused.stderr)
        self.sh("rm /root/kb/scripts/tool /root/kb/tools && ln -s ../../../etc/passwd /root/kb/docs/passwd")
        refused = self.sh("mu-dsh skill add company-kb /root/kb --description x", check=False)
        self.assertIn("leaves the skill directory; only an absolute link may point outside it", refused.stderr)
        self.sh("mu-dsh skill remove company-kb && rm -rf /root/kb /srv/tools")

    def test_11d_image_generation(self):
        """With a ChatGPT sign-in and nothing configured, the relay draws images and every
        user's dsh lists the generate-image skill, which an agent runs as its user."""
        skill = "/var/opt/mu-dsh/dsh/node_modules/mu-dsh-defaults/skills/generate-image"
        key = self.gateway_state()["users"]["alice"]["llm_key"]

        def draw(body: dict) -> tuple[str, str]:
            out = self.sh(f"curl -s -w '\\n%{{http_code}}' -H 'Authorization: Bearer {key}' -H 'content-type: application/json' "
                          "-d @- http://127.0.0.1:8401/codex/v1/images/generations", input=json.dumps(body), check=False).stdout
            answer, _, status = out.rpartition("\n")
            return status, answer

        # Signed out (test_11b signed out): the relay knows which model would draw, the cheapest
        # in the installed dsh's Codex catalog, but there is no skill and drawing needs a sign-in.
        package = f"/var/opt/mu-dsh/dsh/versions/{vmlib.DSH_VERSION}/lib/node_modules/@deepseek-ai/dsh"
        catalog = json.loads(self.sh(
            "python3 -I -c 'import json, sys; sys.path.insert(0, \"/opt/mu-dsh\"); from pathlib import Path; "
            "from control.codexcatalog import CodexCatalog; "
            f"print(json.dumps(CodexCatalog().read(Path(\"{package}\"), \"/opt/node/bin/node\")))'"
        ).stdout)
        cheapest = min((m for m in catalog if m["cost"] is not None), key=lambda m: m["cost"])["id"]
        self.assertEqual(self.gateway_state()["relay"]["codex"]["image_model"], cheapest)
        self.sh(f"test ! -e {skill}")
        self.assertEqual(draw({"prompt": "a fox"})[0], "503")
        self.assertIn("image generation: off", self.sh("mu-dsh codex status", check=False).stdout)

        # Signing in is all it takes: the daemon notices, lists the skill, and restarts every dsh once.
        before = self.gateway_state()["users"]["alice"]["token"]
        credential = {"type": "oauth", "access": "e30.e30.sig", "refresh": "rt-img", "expires": int(time.time() * 1000) + 864_000_000,
                      "accountId": "acct-vm"}
        self.sh("runuser -u mu-dsh -- sh -c 'umask 077 && cat > /var/opt/mu-dsh/gateway/codex.json'", input=json.dumps(credential))
        wait_until(lambda: self.sh(f"test -f {skill}/SKILL.md", check=False).returncode == 0, timeout=30, what="the generate-image skill")
        self.wait_state(lambda s: s["users"]["alice"]["up"] and s["users"]["alice"]["token"] != before, "alice's dsh restarted")
        self.assertIn("image generation: on", self.sh("mu-dsh codex status").stdout)
        self.assertIn("MUDSH_RELAY_URL=http://127.0.0.1:8401\n", self.sh("cat /home/alice/.dsh/.env").stdout)
        self.assertIn('/opt/node/bin/node "<base directory>/generate-image.mjs"', self.sh(f"cat {skill}/SKILL.md").stdout)

        # The model (the fake, scripted) loads the skill and runs its script, which reads alice's
        # relay key from her ~/.dsh/.env; the relay has the image model call the image tool.
        turns = [
            {"tool": "skill", "arguments": {"name": "generate-image"}},
            {"tool": "bash", "arguments": {
                "command": f"/opt/node/bin/node {skill}/generate-image.mjs 'a red fox in snow' -o /home/alice/fox.png --size 1536x1024",
                "description": "Generate the image"}},
            {"text": "done"},
        ]
        requests = [r for r in self.headless_as("alice", turns) if r["path"] == "/v1/chat/completions"]
        self.assertIn("- `generate-image`: Make or edit a raster image", self.skill_catalog(requests[0]))
        results = [m["content"] if isinstance(m["content"], str) else json.dumps(m["content"])
                   for m in requests[-1]["messages"] if m["role"] == "tool"]
        self.assertEqual(len(results), 2, results)
        self.assertIn(f"Base directory for this skill: {skill}", results[0])
        self.assertIn("/home/alice/fox.png", results[1])
        self.assertIn("revised prompt: FAKE_REVISED_PROMPT", results[1])
        self.assertEqual(self.sh("stat -c %U /home/alice/fox.png").stdout.strip(), "alice")
        self.assertEqual(self.sh("base64 -w0 /home/alice/fox.png").stdout, FAKE_PNG)
        [drawn] = [r for r in self.fake_llm_requests() if r["path"] == "/backend-api/codex/responses"]
        self.assertEqual((drawn["model"], drawn["account"], drawn["store"]), (cheapest, "acct-vm", False))
        self.assertEqual(drawn["tools"], [{"type": "image_generation", "size": "1536x1024", "output_format": "png"}])
        self.assertEqual(drawn["tool_choice"], {"type": "image_generation"})
        self.assertEqual(drawn["input"], [{"role": "user", "content": [{"type": "input_text", "text": "a red fox in snow"}]}])
        log = self.sh("journalctl --no-pager -u mu-dsh-gateway | grep 'relay: user=alice POST /codex/v1/images/generations -> codex 200'", check=False)
        self.assertTrue(log.stdout, "relay did not log alice's image request")
        self.assertEqual(draw({"prompt": "a fox", "n": 2})[0], "400")

        # Signing out takes the skill away again; the script says who can fix it.
        before = self.gateway_state()["users"]["alice"]["token"]
        self.assertIn("image generation is off", self.sh("mu-dsh codex logout").stdout)
        wait_until(lambda: self.sh(f"test ! -e {skill}", check=False).returncode == 0, timeout=30, what="the skill gone")
        self.wait_state(lambda s: s["users"]["alice"]["up"] and s["users"]["alice"]["token"] != before, "alice's dsh restarted")
        self.sh("cp -r /opt/mu-dsh/skills/generate-image /tmp/gi && chmod -R a+rX /tmp/gi")
        refused = self.sh("runuser -l alice -c '/opt/node/bin/node /tmp/gi/generate-image.mjs \"a fox\" -o /tmp/no.png'", check=False)
        self.sh("rm -rf /tmp/gi /home/alice/fox.png")
        self.assertEqual(refused.returncode, 1)
        self.assertIn("sudo mu-dsh codex login", refused.stderr)

    def headless_as(self, user: str, turns: list[dict] | None = None) -> list[dict]:
        """Run `dsh headless` as the user with the fake model playing ``turns``; the
        recorded requests that offered tools (the agent's, not the session title's)."""
        self.sh("curl -sf -X DELETE http://127.0.0.1:9000/requests")
        self.sh("curl -sf -X POST -H 'content-type: application/json' -d @- http://127.0.0.1:9000/script",
                input=json.dumps({"turns": turns or []}))
        self.sh(f"runuser -l {user} -c '/var/opt/mu-dsh/dsh/bin/dsh headless \"go\"'", timeout=180)
        requests = [r for r in self.fake_llm_requests() if r.get("tools")]
        self.assertTrue(requests, "the agent made no model request")
        return requests

    @staticmethod
    def skill_catalog(request: dict) -> str | None:
        """The skill list dsh gave the model, if any."""
        text = json.dumps(request["messages"])
        m = re.search(r"<available_skills>(.*?)</available_skills>", text)
        return json.loads(f'"{m.group(1)}"') if m else None

    def test_11b_codex(self):
        # Not signed in yet: users' dsh lists the Codex models, but calls fail with a pointer to the admin.
        self.assertEqual(self.sh("mu-dsh codex status", check=False).returncode, 1)
        self.assertEqual(self.codex_call_status(), "503")
        self.assertIn("not signed in to ChatGPT", self.sh("mu-dsh check-config").stdout)

        # What `mu-dsh codex login` saves after the device sign-in (which needs OpenAI itself).
        claims = {"https://api.openai.com/auth": {"chatgpt_account_id": "acct-vm", "chatgpt_plan_type": "pro"},
                  "https://api.openai.com/profile": {"email": "team@example.test"}}
        access = "e30." + base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=") + ".sig"
        credential = {"type": "oauth", "access": access, "refresh": "rt-vm", "expires": int(time.time() * 1000) + 864_000_000,
                      "accountId": "acct-vm"}
        signin = "/var/opt/mu-dsh/gateway/codex.json"
        # `mu-dsh codex` runs the gateway's tool as the gateway's user, never as root: a file
        # only root may read stays unreadable to it.
        self.sh(f"umask 077 && cat > {signin}", input=json.dumps(credential))
        refused = self.sh("mu-dsh codex status", check=False)
        self.assertEqual(refused.returncode, 2)
        self.assertIn("EACCES", refused.stderr)
        self.sh(f"rm {signin} && runuser -u mu-dsh -- sh -c 'umask 077 && cat > {signin}'", input=json.dumps(credential))
        self.assertIn("team@example.test (pro), id acct-vm", self.sh("mu-dsh codex status").stdout)

        # The bundle lists the npm-installed dsh's Codex catalog, each model with its thinking levels.
        package = f"/var/opt/mu-dsh/dsh/versions/{vmlib.DSH_VERSION}/lib/node_modules/@deepseek-ai/dsh"
        models = json.loads(self.sh(
            "python3 -I -c 'import json, sys; sys.path.insert(0, \"/opt/mu-dsh\"); from pathlib import Path; "
            "from control.codexcatalog import CodexCatalog; from control.config import CodexConfig; "
            f"print(json.dumps(CodexCatalog().models(CodexConfig(\"\", \"\", \"\", \"\"), Path(\"{package}\"), \"/opt/node/bin/node\")))'"
        ).stdout)
        model = next(m for m in models if "xhigh" in (m["reasoningEfforts"] or {}))
        bundle = self.sh("cat /var/opt/mu-dsh/dsh/node_modules/mu-dsh-defaults/cordis.patch.yml").stdout
        self.assertIn('mu-dsh-codex:\n        displayName: "ChatGPT (Codex)"\n        api: "openai-responses"', bundle)
        self.assertIn(f'- id: "{model["id"]}"', bundle)

        # alice picks it at xhigh; her dsh's request reaches "Codex" as the shared account, effort intact.
        patch = "/home/alice/.dsh/profiles/headless/cordis.patch.yml"
        self.sh(f"runuser -u alice -- tee {patch} >/dev/null", input=(
            "- id: agent-default-model\n  config:\n    provider: mu-dsh-codex\n"
            f"    model: {model['id']}\n    reasoningEffort: xhigh\n"
        ))
        try:
            self.sh("curl -sf -X DELETE http://127.0.0.1:9000/requests")
            self.assertIn(FAKE_REPLY, self.sh("runuser -l alice -c '/var/opt/mu-dsh/dsh/bin/dsh headless \"Say hi\"'", timeout=180).stdout)
        finally:
            self.sh(f"runuser -u alice -- tee {patch} >/dev/null", input="[]\n")
        # The turn itself, and dsh's session title (at the model's least effort), in either order.
        requests = self.fake_llm_requests()
        for r in requests:
            self.assertEqual(r["path"], "/backend-api/codex/responses")
            self.assertEqual((r["authorization"], r["account"], r["beta"]), (f"Bearer {access}", "acct-vm", "responses=experimental"))
            self.assertEqual((r["model"], r["store"], r["include"]), (model["id"], False, ["reasoning.encrypted_content"]))
            self.assertIn(r["reasoning"]["effort"], model["reasoningEfforts"].values())
        self.assertIn(model["reasoningEfforts"]["xhigh"], [r["reasoning"]["effort"] for r in requests])
        log = self.sh("journalctl --no-pager -u mu-dsh-gateway | grep 'relay: user=alice POST /codex/v1/responses -> codex 200'", check=False)
        self.assertTrue(log.stdout, "relay did not log alice's Codex request")

        # Codex alone: without [llm], the Codex model is everyone's default and /v1 is refused.
        config = self.sh("cat /etc/opt/mu-dsh/config.toml").stdout
        codex_only = config[: config.index("[llm]")] + config[config.index("[codex]"):].replace(
            "[codex]\n", f'[codex]\ndefault_model = "{model["id"]}"\n', 1
        )
        self.sh("cat > /etc/opt/mu-dsh/config.toml", input=codex_only)
        self.assertIn(f"default model: mu-dsh-codex / {model['id']}", self.sh("mu-dsh check-config").stdout)
        self.sh("systemctl reload mu-dsh")
        bundle_file = "/var/opt/mu-dsh/dsh/node_modules/mu-dsh-defaults/cordis.patch.yml"
        wait_until(lambda: '      mu-dsh:\n' not in self.sh(f"cat {bundle_file}").stdout, timeout=60, what="bundle without [llm]")
        self.wait_up("alice")
        try:
            self.sh("curl -sf -X DELETE http://127.0.0.1:9000/requests")
            self.assertIn(FAKE_REPLY, self.sh("runuser -l alice -c '/var/opt/mu-dsh/dsh/bin/dsh headless \"Say hi\"'", timeout=180).stdout)
            self.assertEqual({r["model"] for r in self.fake_llm_requests()}, {model["id"]})
            self.assertEqual(self.relay_status(self.gateway_state()["users"]["alice"]["llm_key"]), "404")
        finally:
            self.sh("cat > /etc/opt/mu-dsh/config.toml", input=config)
            self.sh("systemctl reload mu-dsh")
        wait_until(lambda: '      mu-dsh:\n' in self.sh(f"cat {bundle_file}").stdout, timeout=60, what="bundle with [llm] again")
        self.wait_up("alice")

        self.assertIn("removed the ChatGPT sign-in", self.sh("mu-dsh codex logout").stdout)
        self.assertEqual(self.codex_call_status(), "503")

    def test_12_crash_recovery(self):
        b = self.signed_in("alice")
        old_token = self.gateway_state()["users"]["alice"]["token"]
        old_pid = self.dsh_pid(20000)
        self.sh(f"kill -9 {old_pid}")
        state = self.wait_state(
            lambda s: s["users"]["alice"]["up"] and s["users"]["alice"]["token"] != old_token,
            "alice restarted with a new token",
            timeout=120,
        )
        self.assertNotEqual(self.dsh_pid(20000), old_pid)
        self.assertTrue(state["users"]["bob"]["up"])
        # The existing browser's dsh cookie survives the restart (secret persisted in ~/.dsh).
        self.reaches(b, "alice")
        # A new browser goes through the new token.
        self.signed_in("alice")

    def test_12a_user_settings_override_defaults_not_policy(self):
        patches = [f"/home/alice/.dsh/profiles/{p}/cordis.patch.yml" for p in ("web", "headless")]
        for path in patches:
            self.sh(f"runuser -u alice -- tee {path} >/dev/null", input=OVERRIDE_DEFAULT_MODEL)
        self.sh("systemctl restart mu-dsh")
        self.wait_up("alice", "bob")
        for path in patches:
            self.assertEqual(self.sh(f"cat {path}").stdout, OVERRIDE_DEFAULT_MODEL, "mu-dsh touched the user's patch")
        config = self.sh("runuser -l alice -c '/var/opt/mu-dsh/dsh/bin/dsh --profile web --dump-config'").stdout
        self.assertRegex(config, r"- id: agent-default-model\n(?:.*\n)*?\s+model: other-model")
        self.assertIn("mode: DISABLED", config)
        self.sh("curl -sf -X DELETE http://127.0.0.1:9000/requests")
        self.assertIn(FAKE_REPLY, self.sh("runuser -l alice -c '/var/opt/mu-dsh/dsh/bin/dsh headless \"Say hi\"'", timeout=180).stdout)
        self.assertEqual(self.fake_llm_requests()[0]["model"], "other-model")
        for path in patches:
            self.sh(f"runuser -u alice -- tee {path} >/dev/null", input="[]\n")

    def workspace(self, b: Browser, action: str) -> Response:
        resp = b.request("POST", "/account/workspace", f"action={action}".encode(), {"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual((resp.status, resp.header("location")), (303, "/u/alice/"), resp.body[:300])
        return resp

    def alice_in(self, mode: str, what: str) -> dict:
        return self.wait_state(lambda s: s["users"]["alice"]["up"] and s["users"]["alice"]["mode"] == mode, what, timeout=180)

    def dsh_argv_and_cwd(self, port: int) -> tuple[str, str]:
        pid = self.dsh_pid(port)
        argv = self.sh(f"tr '\\0' ' ' < /proc/{pid}/cmdline").stdout
        return argv, self.sh(f"readlink /proc/{pid}/cwd").stdout.strip()

    def test_12b_broken_config_and_recovery_mode(self):
        b = self.signed_in("alice")
        patch = "/home/alice/.dsh/profiles/web/cordis.patch.yml"
        broken = "- id: agent-default-model\n  config: [oops\n"
        self.sh(f"runuser -u alice -- tee {patch} >/dev/null", input=broken)
        # A variable dsh refuses in .env stops it before it even reads the profile.
        self.sh("runuser -u alice -- tee -a /home/alice/.dsh/.env >/dev/null", input="PATH=/broken\n")
        self.sh(f"kill -9 {self.dsh_pid(20000)}")
        state = self.wait_state(lambda s: "PATH" in (s["users"]["alice"]["error"] or ""), "alice's dsh error published", timeout=120)
        self.assertIn("only the launching environment may set", state["users"]["alice"]["error"])
        page = b.get("/u/alice/")
        self.assertEqual(page.status, 503)
        self.assertIn(b"Start in recovery mode", page.body)

        self.workspace(b, "recover")
        self.alice_in("recovery", "alice up in recovery mode")
        argv, cwd = self.dsh_argv_and_cwd(20000)
        self.assertIn("--profile mu-dsh-recovery", argv)
        self.assertEqual(cwd, "/home/alice/.dsh")
        self.assertIn("# mu-dsh recovery disabled this line; dsh refuses PATH in .env: PATH=/broken",
                      self.sh("cat /home/alice/.dsh/.env").stdout)
        self.assertEqual(self.sh(f"cat {patch}").stdout, broken, "recovery leaves the user's settings alone")
        self.assertIn(b"Recovery mode.", b.get("/").body)
        self.assertEqual(b.follow("/u/alice/")[-1].status, 200, "the workspace works in recovery mode")

        self.sh(f"runuser -u alice -- tee {patch} >/dev/null", input="[]\n")
        self.workspace(b, "restart")  # "Leave recovery mode"
        self.alice_in("normal", "alice up normally again")
        self.assertIn("--profile web", self.dsh_argv_and_cwd(20000)[0])
        self.assertNotIn(b"Recovery mode.", b.get("/").body)

    def test_12c_restart_reset_and_admin_commands(self):
        b = self.signed_in("alice")
        old_pid, old_token = self.dsh_pid(20000), self.gateway_state()["users"]["alice"]["token"]
        self.workspace(b, "restart")
        self.wait_state(lambda s: s["users"]["alice"]["up"] and s["users"]["alice"]["token"] != old_token, "alice restarted")
        self.assertNotEqual(self.dsh_pid(20000), old_pid)
        self.reaches(b, "alice")  # the browser stays signed in to dsh

        patch = "/home/alice/.dsh/profiles/web/cordis.patch.yml"
        self.sh(f"runuser -u alice -- tee {patch} >/dev/null", input=OVERRIDE_DEFAULT_MODEL)
        old_token = self.gateway_state()["users"]["alice"]["token"]
        self.assertIn(b'value="reset"', b.get("/account/reset").body)
        self.workspace(b, "reset")
        self.wait_state(lambda s: s["users"]["alice"]["up"] and s["users"]["alice"]["token"] != old_token, "alice reset")
        self.assertEqual(self.sh(f"cat {patch}").stdout, "[]\n")
        self.assertEqual(self.sh(f"cat {patch}.bak-*").stdout, OVERRIDE_DEFAULT_MODEL)

        out = self.sh("mu-dsh user restart alice --recovery").stdout
        self.assertIn("recovery mode", out)
        self.alice_in("recovery", "alice in recovery via the CLI")
        self.assertRegex(self.sh("mu-dsh user list").stdout, r"alice\s+created\s+20000\s+yes\s+up \(recovery mode\)")
        # Recovery mode does not outlive the service.
        self.sh("systemctl restart mu-dsh", timeout=180)
        self.wait_up("alice", "bob")
        self.alice_in("normal", "alice normal after a service restart")
        bob_pid = self.dsh_pid(20001)
        self.sh("mu-dsh user restart alice")
        self.alice_in("normal", "alice up after a CLI restart")
        self.assertIn("set alice's web profile settings aside", self.sh("mu-dsh user reset-settings alice").stdout)
        self.wait_up("alice")
        self.assertEqual(self.dsh_pid(20001), bob_pid, "other users are not restarted")
        refused = self.sh("mu-dsh user restart carol", check=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("not an enabled mu-dsh user", refused.stderr)

    def test_13_password_change(self):
        shadow = self.sh("getent shadow alice").stdout
        b = self.browser()
        self.assertIn("web sign-in password changed", self.sh("mu-dsh user passwd alice --password-stdin", input="alice-pass-2\n").stdout)
        self.assertEqual(b.login("alice", "alice-pass-1").status, 401)
        self.assertEqual(b.login("alice", "alice-pass-2").status, 303)
        # The user changes it from the web, under mu-dsh's rules.
        form = {"Content-Type": "application/x-www-form-urlencoded"}
        weak = b.request("POST", "/account/password", b"current=alice-pass-2&new=short&repeat=short", form)
        self.assertEqual(weak.status, 400)
        self.assertIn(b"at least 8 characters", weak.body)
        strong = "Tq8#vLz2-mWp"
        change = f"current=alice-pass-2&new={strong}&repeat={strong}".encode().replace(b"#", b"%23")
        done = b.request("POST", "/account/password", change, form)
        self.assertEqual((done.status, done.header("location")), (303, "/?changed=password"), done.body[-300:])
        PASSWORDS["alice"] = strong
        self.assertEqual(self.browser().login("alice", "alice-pass-2").status, 401)
        self.assertEqual(self.browser().login("alice", strong).status, 303)
        # Neither change touched the Unix account, and a Unix password does not sign in to the web.
        self.assertEqual(self.sh("getent shadow alice").stdout, shadow)
        self.sh("chpasswd", input="alice:unix-only-pass\n")
        self.assertEqual(self.browser().login("alice", "unix-only-pass").status, 401)
        self.assertEqual(self.browser().login("alice", strong).status, 303)
        self.sh("usermod --lock alice")  # nor does locking it stop the web sign-in; `user disable` does
        self.assertEqual(self.browser().login("alice", strong).status, 303)

    def test_14_add_existing_account(self):
        # carol's account predates mu-dsh: `user create` refuses it (test_04), `user add` serves it,
        # but not while it has a ~/.dsh of its own or is in a root-equivalent group.
        add = "mu-dsh user add carol --password-stdin"
        PASSWORDS["carol"] = "carol-web-1"
        self.sh("runuser -u carol -- mkdir /home/carol/.dsh")
        refused = self.sh(add, input="carol-web-1\n", check=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("already has /home/carol/.dsh", refused.stderr)
        self.sh("rm -r /home/carol/.dsh && groupadd -f docker && usermod -aG docker carol")
        refused = self.sh(add, input="carol-web-1\n", check=False)
        self.assertIn("carol is in docker", refused.stderr)
        self.assertIn("--allow-privileged", refused.stderr)
        self.sh("gpasswd -d carol docker")
        shadow = self.sh("getent shadow carol").stdout
        self.assertIn("added carol's existing Unix account", self.sh(add, input="carol-web-1\n").stdout)
        self.wait_up("carol")
        self.assertEqual(self.sh("stat -c '%U %a' /home/carol/.dsh").stdout.split(), ["carol", "700"])
        self.assertRegex(self.sh("mu-dsh user list").stdout, r"carol\s+added\s+20002\s+yes\s+up")
        self.signed_in("carol")
        self.assertEqual(self.sh("getent shadow carol").stdout, shadow, "the account itself is untouched")
        # Each kind leaves the way it came.
        self.assertIn("use `user remove`", self.sh("mu-dsh user delete carol", check=False).stderr)
        self.assertIn("use `user delete`", self.sh("mu-dsh user remove alice", check=False).stderr)
        # Removing carol deletes her ~/.dsh and nothing else of hers.
        self.sh("runuser -u carol -- touch /home/carol/keep.txt")
        self.sh("runuser -u carol -- nohup sleep 700 </dev/null >/dev/null 2>&1 &")
        self.assertIn("removed carol", self.sh("mu-dsh user remove carol").stdout)
        self.assertIsNone(self.dsh_pid(20002))
        self.sh("test ! -e /home/carol/.dsh && test -e /home/carol/keep.txt && id carol")
        self.assertEqual(self.sh("pgrep -f 'sleep 700'", check=False).returncode, 0, "carol's own process was killed")
        self.assertEqual(self.browser().login("carol", PASSWORDS["carol"]).status, 401)
        self.assertNotIn("carol", self.gateway_state()["users"])
        self.sh("pkill -f 'sleep 700'")
        # Added again with a fresh ~/.dsh, and kept: --purge must only remove her (test_21).
        self.sh(add, input="carol-web-1\n")
        self.wait_up("carol")

    def test_15_disable_and_enable(self):
        b = self.signed_in("bob")
        self.sh("mu-dsh user disable bob")
        wait_until(lambda: self.dsh_pid(20001) is None, timeout=60, what="bob's dsh stopped")
        wait_until(lambda: b.get("/u/bob/").status == 303, timeout=30, what="bob's session rejected")
        self.assertEqual(self.browser().login("bob", PASSWORDS["bob"]).status, 401)
        self.assertRegex(self.sh("mu-dsh user list").stdout, r"bob\s+created\s+20001\s+no\s+disabled")
        self.sh("mu-dsh user enable bob")
        self.wait_up("bob")
        self.signed_in("bob")

    def test_16_rotate_key(self):
        old_key = self.gateway_state()["users"]["alice"]["llm_key"]
        old_pid = self.dsh_pid(20000)
        self.sh("mu-dsh user rotate-key alice")
        state = self.wait_state(
            lambda s: s["users"]["alice"]["llm_key"] != old_key and s["users"]["alice"]["up"],
            "new key and alice back up",
        )
        new_key = state["users"]["alice"]["llm_key"]
        self.assertNotEqual(self.dsh_pid(20000), old_pid, "dsh should restart with the new key")
        self.assertIn(f"MUDSH_LLM_KEY={new_key}", self.sh("cat /home/alice/.dsh/.env").stdout)
        wait_until(lambda: self.relay_status(old_key) == "401", timeout=30, what="old key rejected")
        self.assertEqual(self.relay_status(new_key), "200")

    def test_17_without_public_url(self):
        """IP-only deployments: with no public_url, the host's own addresses and names work."""
        config = self.sh("cat /etc/opt/mu-dsh/config.toml").stdout
        self.assertIn("public_url", config)
        old_pid = self.dsh_pid(20000)
        self.sh("sed -i '/^public_url/d' /etc/opt/mu-dsh/config.toml && systemctl reload mu-dsh")
        wait_until(lambda: (pid := self.dsh_pid(20000)) is not None and pid != old_pid, what="alice's dsh restarted")
        self.wait_up("alice", "bob")
        ip = self.sh("ip -4 -o addr show scope global | awk '{print $4}' | cut -d/ -f1 | head -1").stdout.strip()
        hostname = self.sh("hostname").stdout.strip()
        for host in (ip, hostname):
            b = Browser(self.vm.http_port, host)
            self.assertEqual(b.login("alice", PASSWORDS["alice"]).status, 303)
            # Past the Starting page the gateway may show until its next read of gateway.json.
            chain = wait_until(lambda: (c := b.follow("/u/alice/"))[-1].status != 503 and c, timeout=10, interval=0.25,
                               what=f"alice's workspace at {host}")
            self.assertEqual(chain[-1].status, 200, (host, [(r.status, r.header("location")) for r in chain]))
            self.assertIn(" 101 ", b.websocket_status("/u/alice/api/remote.mux") + " ")
        # Restore the configured public URL for the remaining tests.
        self.sh("cat > /etc/opt/mu-dsh/config.toml", input=config)
        self.sh("systemctl reload mu-dsh")
        wait_until(lambda: self.dsh_pid(20000) not in (None, old_pid) and self.gateway_state()["users"]["alice"]["up"]
                   and self.signed_in("alice") is not None, what="gw.test trusted again")

    def test_17a_reverse_proxy(self):
        """nginx and Caddy in front, at the root of a host name and under a path, on a port
        other than 80/443; the proxy, not a browser, is trusted."""
        config = self.sh("cat /etc/opt/mu-dsh/config.toml").stdout
        public = f"http://{PUBLIC_HOST}:{self.vm.http_port}"
        try:
            for proxy, (site, text, client_seen) in PROXIES.items():
                for base in ("", "/dsh"):
                    with self.subTest(proxy=proxy, base=base or "/"):
                        # The gateway moves to loopback behind the proxy, which takes the forwarded port.
                        proxied = (config.replace('listen = "0.0.0.0:8080"', 'listen = "127.0.0.1:8081"\ntrusted_proxies = ["127.0.0.1"]')
                                   .replace(f'public_url = "{public}"', f'public_url = "{public}{base}"'))
                        self.reconfigure(proxied, "http://127.0.0.1:8081/healthz")
                        self.sh("systemctl stop nginx caddy")
                        self.sh(f"cat > {site}", input=text.replace("LOCATION", base or "/"))
                        self.sh(f"systemctl start {proxy}")
                        wait_until(lambda: self.browser().get(f"{base}/healthz").status == 200, what=f"the gateway through {proxy}")
                        self.check_through_proxy(base, client_seen)
        finally:
            self.sh("systemctl stop nginx caddy; rm -f /etc/nginx/conf.d/mu-dsh.conf")
            self.reconfigure(config, "http://127.0.0.1:8080/healthz")

    def test_17b_several_public_urls(self):
        """public_url as a list: each one's host works, dsh included; others dsh still refuses."""
        config = self.sh("cat /etc/opt/mu-dsh/config.toml").stdout
        public = f"http://{PUBLIC_HOST}:{self.vm.http_port}"
        several = config.replace(f'public_url = "{public}"', f'public_url = ["{public}", "http://alt.test:{self.vm.http_port}"]')
        self.assertNotEqual(several, config)
        try:
            self.reconfigure(several, "http://127.0.0.1:8080/healthz")
            argv = self.sh(f"tr '\\0' ' ' < /proc/{self.dsh_pid(20000)}/cmdline").stdout
            self.assertIn(f"--public-url {public}/u/alice/", argv)
            self.assertIn("--trusted-host gw.test --trusted-host alt.test", argv)
            for host in (PUBLIC_HOST, "alt.test"):
                b = Browser(self.vm.http_port, host)
                self.assertEqual(b.login("alice", PASSWORDS["alice"]).status, 303)
                chain = wait_until(lambda: (c := b.follow("/u/alice/"))[-1].status != 503 and c, timeout=10, interval=0.25,
                                   what=f"alice's workspace at {host}")
                self.assertEqual(chain[-1].status, 200, (host, [(r.status, r.header("location")) for r in chain]))
                self.assertIn(" 101 ", b.websocket_status("/u/alice/api/remote.mux") + " ", host)
            # A name not listed reaches the gateway, but dsh refuses it.
            other = Browser(self.vm.http_port, "other.test")
            self.assertEqual(other.login("alice", PASSWORDS["alice"]).status, 303)
            other.follow("/u/alice/")
            self.assertIn(" 403 ", other.websocket_status("/u/alice/api/remote.mux") + " ")
        finally:
            self.reconfigure(config, "http://127.0.0.1:8080/healthz")

    def reconfigure(self, config: str, health: str) -> None:
        """Apply a config with other gateway settings; wait for the gateway, and for alice's dsh
        to restart if its public URL changed."""
        public_url = re.compile(r"^public_url = .*$", re.M)
        restarts = public_url.search(config).group() != public_url.search(self.sh("cat /etc/opt/mu-dsh/config.toml").stdout).group()
        old_pid = self.dsh_pid(20000)
        self.sh("cat > /etc/opt/mu-dsh/config.toml", input=config)
        self.sh("systemctl reload mu-dsh")
        if restarts:
            wait_until(lambda: self.dsh_pid(20000) not in (None, old_pid), what="alice's dsh restarted")
        self.wait_up("alice", "bob")
        wait_until(lambda: self.sh(f"curl -sf {health}", check=False).returncode == 0, what=f"gateway at {health}")

    def check_through_proxy(self, base: str, client_seen: str) -> None:
        b = Browser(self.vm.http_port, PUBLIC_HOST, base=base)
        if base:
            # The proxy answers what is outside its location itself; the gateway refuses it too.
            self.assertEqual(self.sh("curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8081/login").stdout, "404")
            self.assertEqual(b.get(base).header("location"), f"{base}/")
        # The browser's own X-Forwarded-For proves nothing; the client is the address the proxy saw.
        self.assertEqual(b.login("alice", "wrong", {"X-Forwarded-For": "203.0.113.7"}).status, 401)
        seen = wait_until(lambda: self.sh(client_seen, check=False).stdout.strip(), timeout=10, what="the proxy's access log")
        self.assertRegex(seen, r"^[0-9a-f.:]+$")
        self.assertNotIn(seen, ("127.0.0.1", "203.0.113.7"))
        log = self.sh("journalctl --no-pager -u mu-dsh-gateway -n 20").stdout
        self.assertIn(f'failed login for "alice" from {seen}', log)

        login = b.login("alice", PASSWORDS["alice"])
        self.assertEqual((login.status, login.header("location")), (303, f"{base}/u/alice/"))
        self.assertIn(f"Path={base}/;", login.header("set-cookie"))
        portal = b.get(f"{base}/").body.decode()
        self.assertIn(f'href="{base}/u/alice/"', portal)
        chain = wait_until(lambda: (c := b.follow(f"{base}/u/alice/"))[-1].status != 503 and c, timeout=20, interval=0.5,
                           what="alice's workspace through the proxy")
        self.assertEqual(chain[-1].status, 200, [(r.status, r.header("location")) for r in chain])
        html = chain[-1].body.decode()
        rooted = re.findall(r'(?:src|href)="(/[^"]*)"', html)
        self.assertEqual([u for u in rooted if not u.startswith(f"{base}/u/alice/")], [], "dsh's page links outside its prefix")
        self.assertIn(" 101 ", b.websocket_status(f"{base}/u/alice/api/remote.mux") + " ")
        # The Files tab's browser half and host half.
        script = re.search(r'\{"id":"mu-dsh-files","url":"([^"]+)"', html)
        self.assertIsNotNone(script)
        self.assertEqual(b.get(f"{base}/u/alice/" + script.group(1)).status, 200)
        file = b.get(f"{base}/u/alice/api/mu-dsh-files.download?path=/home/alice/results/a.txt")
        self.assertEqual((file.status, file.body), (200, b"alpha"))
        out = b.request("POST", f"{base}/logout")
        self.assertEqual(out.header("location"), f"{base}/login")

    def test_18_service_restart(self):
        self.sh("systemctl restart mu-dsh", timeout=300)
        wait_until(lambda: self.sh("systemctl is-active mu-dsh-gateway", check=False).stdout.strip() == "active", what="gateway active")
        self.wait_up("alice", "bob")
        self.signed_in("alice")
        self.signed_in("bob")

    def test_19_reboot(self):
        self.sh("systemctl reboot", check=False, timeout=15)
        time.sleep(5)
        self.vm.wait_ssh(timeout=300)
        self.wait_up("alice", "bob", timeout=300)
        self.signed_in("alice")

    def test_20_user_delete(self):
        self.sh("runuser -u alice -- nohup sleep 600 </dev/null >/dev/null 2>&1 &")  # a stray process of alice's
        self.assertEqual(self.sh("pgrep -x sleep", check=False).returncode, 0)
        out = self.sh("mu-dsh user delete alice")
        self.assertIn("deleted alice", out.stdout)
        self.assertIsNone(self.dsh_pid(20000))
        self.assertNotEqual(self.sh("id alice", check=False).returncode, 0)
        self.sh("test ! -e /home/alice")
        self.assertEqual(self.sh("pgrep -x sleep", check=False).returncode, 1, "alice's processes survived")
        self.assertEqual(self.browser().login("alice", PASSWORDS["alice"]).status, 401)
        self.assertNotIn("alice", self.gateway_state()["users"])
        self.assertTrue(self.gateway_state()["users"]["bob"]["up"])

    def test_21_uninstall(self):
        self.sh("cd /root/mu-dsh && ./install.sh --uninstall --purge", timeout=120)
        for path in ["/opt/mu-dsh", "/etc/opt/mu-dsh", "/var/opt/mu-dsh", "/etc/systemd/system/mu-dsh.service",
                     "/etc/systemd/system/mu-dsh-gateway.service"]:
            self.sh(f"test ! -e {path}")
        self.sh("test ! -L /usr/local/sbin/mu-dsh")
        self.assertNotEqual(self.sh("id mu-dsh", check=False).returncode, 0)
        self.assertIsNone(self.dsh_pid(20001))
        # --purge deletes the accounts mu-dsh created; an added one loses only its ~/.dsh.
        self.assertNotEqual(self.sh("id bob", check=False).returncode, 0)
        self.sh("test ! -e /home/bob")
        self.sh("id carol && test -e /home/carol/keep.txt && test ! -e /home/carol/.dsh")


if __name__ == "__main__":
    unittest.main(failfast=True, verbosity=2)
