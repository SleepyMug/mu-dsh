"""Host-side unit tests for the control plane. Run: python3 -m unittest discover -s tests/unit"""

from __future__ import annotations

import base64
import json
import os
import pwd
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from control import codexauth, codexcatalog  # noqa: E402
from control import config as config_mod  # noqa: E402
from control import dshenv, managed, passwords, state, supervisor  # noqa: E402
from control import accounts as accounts_mod  # noqa: E402
from control.accounts import Account, AccountError, Accounts  # noqa: E402
from control import dshinstall  # noqa: E402
from control.dshinstall import DshInstaller, InstallError  # noqa: E402
from control.admin import UserAdmin  # noqa: E402
from control.controlserver import ControlServer  # noqa: E402
from control.changes import Changes  # noqa: E402
from control.provision import Provision, Provisioner  # noqa: E402
from control.sitelayers import Layers, SiteLayerError, SiteLayers  # noqa: E402
from control import skills as skills_mod  # noqa: E402
from control.skills import SiteSkills, SkillError  # noqa: E402
from control.state import SessionSecret, StateFile  # noqa: E402
from control.users import User, UserError, UserStore, allocate_port  # noqa: E402
from control.workspace import WorkspaceRequests  # noqa: E402

CONFIG = textwrap.dedent(
    """
    [gateway]
    listen = "0.0.0.0:8080"
    public_url = "http://gw.example:8080/"

    [relay]
    listen = "127.0.0.1:8401"

    [runtime]
    node = "/opt/node/bin/node"
    npm = "/opt/node/bin/npm"

    [dsh]
    version = "0.2.1-rc.5"

    [dsh.env]
    HTTPS_PROXY = "http://proxy.example:3128"
    no_proxy = "llm.example,.corp.example"
    NODE_EXTRA_CA_CERTS = "/etc/ssl/corp.pem"
    PIP_INDEX_URL = "https://pypi.corp.example/simple"

    [llm]
    base_url = "https://llm.example/v1"
    api_key = "sk-real"
    default_model = "big"

    [llm.compat]
    thinkingFormat = "qwen"

    [[llm.models]]
    id = "small"
    context_window = 32768

    [[llm.models]]
    id = "big"
    name = "Big Model"
    context_window = 131072
    max_tokens = 8192
    input = ["text", "image"]
    """
)


def parse(text: str = CONFIG) -> config_mod.Config:
    import tomllib

    return config_mod.parse(tomllib.loads(text))


class ConfigTest(unittest.TestCase):
    def test_parses_and_normalizes(self):
        cfg = parse()
        self.assertEqual(cfg.gateway.public_url, "http://gw.example:8080")
        self.assertEqual(cfg.public_host, "gw.example")
        self.assertEqual(cfg.relay.base_url, "http://127.0.0.1:8401/v1")
        self.assertEqual(cfg.dsh.port_base, 20000)
        self.assertEqual(cfg.llm.provider_id, "mu-dsh")
        self.assertEqual(cfg.llm.models[1], {"id": "big", "name": "Big Model", "contextWindow": 131072, "maxTokens": 8192, "input": ["text", "image"]})

    def test_rejects_bad_values(self):
        cases = {
            'public_url = "http://gw.example:8080/"': 'public_url = "http://gw.example/a/../b"',
            'default_model = "big"': 'default_model = "missing"',
            'listen = "0.0.0.0:8080"': 'listen = "8080"',
            'base_url = "https://llm.example/v1"': 'base_url = "llm.example"',
        }
        for old, new in cases.items():
            with self.subTest(new=new), self.assertRaises(config_mod.ConfigError):
                parse(CONFIG.replace(old, new))

    def test_runtime_paths_are_required_and_absolute(self):
        self.assertEqual(parse().runtime, config_mod.RuntimeConfig("/opt/node/bin/node", "/opt/node/bin/npm"))
        for old, new, message in [
            ('npm = "/opt/node/bin/npm"\n', "", "runtime.npm is required"),
            ('node = "/opt/node/bin/node"', 'node = "node"', "runtime.node must be an absolute path"),
            ('npm = "/opt/node/bin/npm"', 'npm = "bin/npm"', "runtime.npm must be an absolute path"),
        ]:
            with self.subTest(new=new), self.assertRaisesRegex(config_mod.ConfigError, message):
                parse(CONFIG.replace(old, new))

    def test_public_url_is_optional(self):
        cfg = parse(CONFIG.replace('public_url = "http://gw.example:8080/"', ""))
        self.assertEqual((cfg.gateway.public_url, cfg.public_host, cfg.gateway.base_path), ("", "", ""))

    def test_public_url_may_have_a_path(self):
        self.assertEqual(parse().gateway.base_path, "")
        for value, base in [("https://example.com/dsh/", "/dsh"), ("https://example.com/tools/dsh", "/tools/dsh")]:
            cfg = parse(CONFIG.replace('"http://gw.example:8080/"', f'"{value}"'))
            self.assertEqual((cfg.gateway.public_url, cfg.gateway.base_path, cfg.public_host), (value.rstrip("/"), base, "example.com"))
        for bad in ["https://example.com/a/../b", "https://example.com//dsh", "https://example.com/d%20sh",
                    "https://example.com/dsh?x=1", "https://example.com/dsh#top"]:
            with self.subTest(bad=bad), self.assertRaises(config_mod.ConfigError):
                parse(CONFIG.replace('"http://gw.example:8080/"', f'"{bad}"'))

    def test_public_url_may_be_a_list(self):
        self.assertEqual(parse().gateway.public_urls, ("http://gw.example:8080",))
        cfg = parse(CONFIG.replace('"http://gw.example:8080/"', '["https://dream.example/mu-dsh", "http://gw.example:8080/mu-dsh/"]'))
        self.assertEqual(cfg.gateway.public_url, "https://dream.example/mu-dsh", "the first is the main one")
        self.assertEqual(cfg.gateway.public_urls, ("https://dream.example/mu-dsh", "http://gw.example:8080/mu-dsh"))
        self.assertEqual((cfg.gateway.base_path, cfg.public_hosts), ("/mu-dsh", ["dream.example", "gw.example"]))
        same_host = parse(CONFIG.replace('"http://gw.example:8080/"', '["https://gw.example", "http://gw.example:8080"]'))
        self.assertEqual(same_host.public_hosts, ["gw.example"])
        for bad, message in [
            ('["https://a.example/x", "https://b.example/y"]', "same path"),
            ('["https://a.example/x", "https://b.example"]', "same path"),
            ('["https://a.example", "http://A.example:443"]', "same host and port"),
            ('["https://a.example", ""]', "a URL, or a list of URLs"),
            ("8080", "a URL, or a list of URLs"),
        ]:
            with self.subTest(bad=bad), self.assertRaisesRegex(config_mod.ConfigError, message):
                parse(CONFIG.replace('"http://gw.example:8080/"', bad))
        self.assertEqual(parse(CONFIG.replace('"http://gw.example:8080/"', "[]")).gateway.public_urls, ())

    def test_trusted_proxies(self):
        self.assertEqual(parse().gateway.trusted_proxies, ())
        cfg = parse(CONFIG.replace('listen = "0.0.0.0:8080"', 'listen = "0.0.0.0:8080"\ntrusted_proxies = ["127.0.0.1", "10.0.0.0/8", "::1/128"]'))
        self.assertEqual(cfg.gateway.trusted_proxies, ("127.0.0.1", "10.0.0.0/8", "::1"))
        for bad in ['["proxy.example"]', '["10.0.0.1/8"]', '"127.0.0.1"']:
            with self.subTest(bad=bad), self.assertRaises(config_mod.ConfigError):
                parse(CONFIG.replace('listen = "0.0.0.0:8080"', f'listen = "0.0.0.0:8080"\ntrusted_proxies = {bad}'))

    def test_dsh_env(self):
        cfg = parse()
        self.assertEqual(cfg.dsh.env[0], ("HTTPS_PROXY", "http://proxy.example:3128"))
        file_env, launch_env = dshenv.split(cfg.dsh.env)
        self.assertEqual([k for k, _ in file_env], ["HTTPS_PROXY", "no_proxy", "PIP_INDEX_URL"])
        self.assertEqual(launch_env, (("NODE_EXTRA_CA_CERTS", "/etc/ssl/corp.pem"),))
        self.assertEqual(parse(CONFIG.replace("[dsh.env]", "[dsh.unused]")).dsh.env, ())

    def test_dsh_env_errors(self):
        for line, message in [
            ('HOME = "/x"', "sets this variable itself"),
            ('MUDSH_LLM_KEY = "x"', "sets this variable itself"),
            ('"BAD-NAME" = "x"', "not a valid"),
            ("FOO = 1", "must be a string"),
            ('FOO = "a\\nb"', "single line"),
            ("FOO = \"it's\"", "single quote"),
        ]:
            with self.subTest(line=line), self.assertRaisesRegex(config_mod.ConfigError, message):
                parse(CONFIG.replace("[dsh.env]\n", f"[dsh.env]\n{line}\n"))
        # Launch-only variables never go to .env, so quotes are fine there.
        parse(CONFIG.replace("[dsh.env]\n", "[dsh.env]\nNODE_OPTIONS = \"--title='x'\"\n"))

    def test_reasoning_efforts_off_without_value(self):
        cfg = parse(CONFIG.replace('max_tokens = 8192', 'max_tokens = 8192\nreasoning_efforts = { off = "", high = "high" }'))
        self.assertEqual(cfg.llm.models[1]["reasoningEfforts"], {"off": None, "high": "high"})
        self.assertIn("\"off\": null\n", managed.defaults_text(cfg))
        self.assertEqual(parse_yaml(managed.defaults_text(cfg))[0]["config"]["providers"]["mu-dsh"]["models"][1]["reasoningEfforts"],
                         {"off": None, "high": "high"})
        with self.assertRaisesRegex(config_mod.ConfigError, "reasoning_efforts.high must be a non-empty string"):
            parse(CONFIG.replace('max_tokens = 8192', 'max_tokens = 8192\nreasoning_efforts = { high = "" }'))

    def test_listen_ipv6(self):
        self.assertEqual(config_mod.Listen.parse("[::1]:80", "x"), config_mod.Listen("::1", 80))

    def test_deepseek_web_search(self):
        self.assertIsNone(parse().deepseek)
        cfg = parse(CONFIG + '\n[deepseek]\napi_key = "sk-ds"\n')
        self.assertEqual(cfg.deepseek, config_mod.DeepseekConfig("sk-ds", "https://api.deepseek.com/v1/tools", False))
        for extra, message in [
            ('api_key = ""', "must not be empty"),
            ('api_key = "k"\nsend_original_question = "yes"', "true or false"),
            ('api_key = "k"\nbase_url = "api.deepseek.com"', "must be an http"),
            ("", "deepseek.api_key is required"),
        ]:
            with self.subTest(extra=extra), self.assertRaisesRegex(config_mod.ConfigError, message):
                parse(CONFIG + "\n[deepseek]\n" + extra + "\n")
        entries = parse_yaml(managed.defaults_text(cfg))
        self.assertIn({"id": "web", "config": {"searchProvider": "deepseek-search-api", "fetchProvider": "http"}}, entries)
        self.assertIn({"id": "web-deepseek-api", "config": {
            "baseURL": "http://127.0.0.1:8401/deepseek/v1/tools", "apiKeyEnv": "MUDSH_LLM_KEY", "sendOriginalQuestion": False,
        }}, entries)
        self.assertNotIn("web-deepseek-api", managed.defaults_text(parse()))
        # The Messages search stays off either way; the Search API is off only without [deepseek].
        off = lambda c: [e["id"] for e in managed.policy_entries(c) if e.get("disabled")]  # noqa: E731
        self.assertEqual(off(parse()), ["web-search-deepseek", "web-deepseek-api"])
        self.assertEqual(off(cfg), ["web-search-deepseek"])
        relay = state.render(cfg, {}, "s", "/s", {})["relay"]
        self.assertEqual(relay["deepseek"], {"upstream": "https://api.deepseek.com/v1/tools", "api_key": "sk-ds"})
        self.assertIsNone(state.render(parse(), {}, "s", "/s", {})["relay"]["deepseek"])

    def test_codex_alone(self):
        without_llm = CONFIG[: CONFIG.index("[llm]")]
        cfg = parse(without_llm + '[codex]\ndefault_model = "gpt-6.2-sol"\n')
        self.assertIsNone(cfg.llm)
        self.assertEqual(cfg.default_provider, ("mu-dsh-codex", "gpt-6.2-sol"))
        with self.assertRaisesRegex(config_mod.ConfigError, "codex.default_model is required without"):
            parse(without_llm + "[codex]\n")
        with self.assertRaisesRegex(config_mod.ConfigError, r"\[llm\], \[codex\], or both"):
            parse(without_llm)
        models = codexcatalog.resolve(CodexCatalogTest().codex(), CODEX_CATALOG)
        entries = managed.defaults_entries(cfg, [], models)
        self.assertEqual(list(entries[0]["config"]["providers"]), ["mu-dsh-codex"])
        self.assertEqual(entries[1]["config"], {"provider": "mu-dsh-codex", "model": "gpt-6.2-sol"})
        payload = state.render(cfg, {}, "sec", "/s", {}, "/c.json")
        self.assertEqual((payload["relay"]["upstream"], payload["relay"]["api_key"]), (None, ""))

    def test_codex(self):
        self.assertIsNone(parse().codex)
        cfg = parse(CONFIG + "\n[codex]\n")
        self.assertEqual(cfg.codex, config_mod.CodexConfig("https://chatgpt.com/backend-api", "mu-dsh-codex", "ChatGPT (Codex)", ""))
        self.assertEqual(cfg.relay.codex_base_url, "http://127.0.0.1:8401/codex/v1")
        listed = parse(CONFIG.replace('default_model = "big"', "") + '\n[codex]\ndefault_model = "b"\n[[codex.models]]\nid = "a"\n[[codex.models]]\nid = "b"\ncontext_window = 9\n')
        self.assertEqual(listed.codex.models, ({"id": "a"}, {"id": "b", "contextWindow": 9}))
        self.assertEqual(listed.codex.default_model, "b")
        for extra, message in [
            ('[codex]\ndefault_model = "x"', "in \\[llm\\] or in \\[codex\\], not both"),
            ('[codex]\nprovider_id = "mu-dsh"', "must differ from llm.provider_id"),
            ('[codex]\nprovider_id = "openai-codex"', "dsh's own Codex route"),
            ('[codex]\nprovider_id = "Codex"', "lowercase hyphenated"),
            ('[codex]\nbase_url = "chatgpt.com"', "codex.base_url must be an http"),
            ('[codex]\ndefault_model = "z"\n[[codex.models]]\nid = "a"', "not one of codex.models"),
            ("codex = 1", "must be a table"),
        ]:
            text = CONFIG + "\n" + extra + "\n" if extra.startswith("[") else extra + "\n" + CONFIG
            if "not both" not in message:
                text = text.replace('default_model = "big"', "")
            with self.subTest(extra=extra), self.assertRaisesRegex(config_mod.ConfigError, message):
                parse(text)


# Catalog models as pi-ai 1.7 describes them.
CODEX_CATALOG = [
    # GPT-5.6: off left out (effort none), xhigh and max mapped.
    {"id": "gpt-5.6-sol", "name": "GPT-5.6 Sol", "reasoning": True, "contextWindow": 272000, "maxTokens": 128000,
     "input": ["text", "image"], "thinkingLevelMap": {"xhigh": "xhigh", "max": "max", "minimal": "low"}},
    # GPT-6.2: off not offered.
    {"id": "gpt-6.2-sol", "name": "GPT-6.2 Sol", "reasoning": True, "contextWindow": 500000, "maxTokens": 128000,
     "input": ["text", "image"], "thinkingLevelMap": {"off": None, "minimal": "low", "low": "low", "medium": "medium",
                                                      "high": "high", "xhigh": "xhigh", "max": "max"}},
    {"id": "plain", "name": "Plain", "reasoning": False, "contextWindow": 1000, "maxTokens": 100, "input": ["text"],
     "thinkingLevelMap": {}},
]


class CodexCatalogTest(unittest.TestCase):
    def codex(self, models=(), default_model="") -> config_mod.CodexConfig:
        return config_mod.CodexConfig("https://chatgpt.com/backend-api", "mu-dsh-codex", "ChatGPT", default_model, tuple(models))

    def test_efforts_spell_out_pi_ais_defaults(self):
        self.assertEqual(
            codexcatalog.efforts(CODEX_CATALOG[0]),
            {"off": "none", "minimal": "low", "low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh", "max": "max"},
        )
        self.assertEqual(
            codexcatalog.efforts(CODEX_CATALOG[1]),
            {"minimal": "low", "low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh", "max": "max"},
        )
        self.assertIs(codexcatalog.efforts(CODEX_CATALOG[2]), False)
        # xhigh and max are pi-ai's opt-in levels; the base levels are offered unless mapped to null.
        self.assertEqual(
            codexcatalog.efforts({"reasoning": True, "thinkingLevelMap": {"minimal": None, "off": "minimal"}}),
            {"off": "minimal", "low": "low", "medium": "medium", "high": "high"},
        )

    def test_resolve(self):
        everything = codexcatalog.resolve(self.codex(), CODEX_CATALOG)
        self.assertEqual([m["id"] for m in everything], ["gpt-5.6-sol", "gpt-6.2-sol", "plain"])
        self.assertEqual(everything[1], {
            "id": "gpt-6.2-sol", "name": "GPT-6.2 Sol", "contextWindow": 500000, "maxTokens": 128000,
            "input": ["text", "image"], "reasoningEfforts": codexcatalog.efforts(CODEX_CATALOG[1]),
        })
        listed = codexcatalog.resolve(self.codex([{"id": "gpt-6.2-sol", "contextWindow": 1000000}], "gpt-6.2-sol"), CODEX_CATALOG)
        self.assertEqual(len(listed), 1)
        self.assertEqual((listed[0]["contextWindow"], listed[0]["maxTokens"]), (1000000, 128000))
        new = {"id": "gpt-7", "contextWindow": 1, "maxTokens": 1, "reasoningEfforts": {"high": "high"}}
        self.assertEqual(codexcatalog.resolve(self.codex([new]), CODEX_CATALOG), [{"name": "gpt-7", "input": ["text"], **new}])
        with self.assertRaisesRegex(codexcatalog.CodexCatalogError, "'gpt-7' is not in .* must set context_window"):
            codexcatalog.resolve(self.codex([{"id": "gpt-7", "contextWindow": 1}]), CODEX_CATALOG)
        with self.assertRaisesRegex(codexcatalog.CodexCatalogError, "default_model 'gpt-9' is not a Codex model"):
            codexcatalog.resolve(self.codex(default_model="gpt-9"), CODEX_CATALOG)
        with self.assertRaisesRegex(codexcatalog.CodexCatalogError, "no chat models"):
            codexcatalog.resolve(self.codex(), [])

    def test_image_model_is_the_cheapest(self):
        catalog = [{"id": "astra", "cost": 10}, {"id": "luna", "cost": 0.1}, {"id": "sol", "cost": 2}, {"id": "new", "cost": None}]
        self.assertEqual(codexcatalog.image_model(["astra", "luna", "sol", "new"], catalog), "luna")
        self.assertEqual(codexcatalog.image_model(["astra", "sol"], catalog), "sol", "only the route's models")
        self.assertEqual(codexcatalog.image_model(["new", "gpt-7"], catalog), "new", "unpriced ones in order")
        self.assertEqual(codexcatalog.image_model(["gpt-7", "sol"], catalog), "sol", "priced ones first")
        self.assertIsNone(codexcatalog.image_model([], catalog))

    def fake_dsh(self, root: Path, exports: dict | None = None) -> Path:
        """dsh -> dsh-base -> dsh-llm-pi-ai -> pi-ai, laid out as npm installs them."""
        modules = root / "lib" / "node_modules" / "@deepseek-ai" / "dsh" / "node_modules"

        def package(path: Path, name: str, extra: dict | None = None) -> Path:
            path.mkdir(parents=True)
            (path / "package.json").write_text(json.dumps({"name": name, "version": "1.0.0", "type": "module", "main": "index.js", **(extra or {})}))
            (path / "index.js").write_text("export {}\n")
            return path

        dsh = package(modules.parent, "@deepseek-ai/dsh")
        package(modules / "@deepseek-ai" / "dsh-base", "@deepseek-ai/dsh-base")
        package(modules / "@deepseek-ai" / "dsh-llm-pi-ai", "@deepseek-ai/dsh-llm-pi-ai")
        pi = package(modules / "@earendil-works" / "pi-ai", "@earendil-works/pi-ai", {
            "exports": exports if exports is not None else {".": {"import": "./index.js"}, "./providers/*": {"import": "./dist/providers/*.js"}},
        })
        (pi / "dist" / "providers").mkdir(parents=True)
        prices = {"gpt-5.6-sol": 4, "gpt-6.2-sol": 2}  # pi-ai's input price, per million tokens
        models = {
            m["id"]: {**m, "api": "openai-codex-responses", "type": "chat", **({"cost": {"input": prices[m["id"]]}} if m["id"] in prices else {})}
            for m in CODEX_CATALOG
        }
        (pi / "dist" / "providers" / "openai-codex.models.js").write_text(f"export const OPENAI_CODEX_MODELS = {json.dumps(models)}\n")
        return dsh

    @unittest.skipUnless(shutil.which("node"), "needs node")
    def test_reads_the_catalog_dsh_resolves(self):
        with tempfile.TemporaryDirectory() as d:
            dsh = self.fake_dsh(Path(d) / "good")
            catalog = codexcatalog.CodexCatalog()
            models = catalog.models(self.codex(), dsh, "node")
            self.assertEqual([m["id"] for m in models], ["gpt-5.6-sol", "gpt-6.2-sol", "plain"])
            self.assertEqual(models[0]["reasoningEfforts"]["off"], "none")
            self.assertEqual([m["cost"] for m in catalog.read(dsh, "node")], [4, 2, None])
            shutil.rmtree(dsh / "node_modules" / "@earendil-works")
            self.assertEqual(catalog.read(dsh, "node")[1]["id"], "gpt-6.2-sol", "read once per install")
            with self.assertRaisesRegex(codexcatalog.CodexCatalogError, "pi-ai"):
                catalog.read(self.fake_dsh(Path(d) / "old", exports={".": "./index.js"}), "node")
            with self.assertRaisesRegex(codexcatalog.CodexCatalogError, "dsh-base"):
                catalog.read(Path(d), "node")


class SkillsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.skills = SiteSkills(self.tmp / "var" / "skills")
        self.src = self.tmp / "kb"
        (self.src / "docs").mkdir(parents=True)
        (self.src / "docs" / "README.md").write_text("how we deploy\n")
        (self.src / "scripts").mkdir()
        (self.src / "scripts" / "hello.sh").write_text("#!/bin/sh\necho hi\n")
        os.chmod(self.src / "scripts" / "hello.sh", 0o700)
        (self.src / ".git").mkdir()
        (self.src / ".git" / "HEAD").write_text("ref: refs/heads/main\n")

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_add_writes_skill_md_and_seals_the_copy(self):
        skill = self.skills.add("company-kb", self.src, "Company runbooks. Use for deployments.")
        target = self.skills.root / "company-kb"
        self.assertEqual((skill.name, skill.description, skill.files), ("company-kb", "Company runbooks. Use for deployments.", 3))
        text = (target / "SKILL.md").read_text()
        self.assertTrue(text.startswith('---\nname: company-kb\ndescription: "Company runbooks. Use for deployments."\n---\n'))
        self.assertIn("- `docs/`\n- `scripts/`", text)
        self.assertEqual(skills_mod.frontmatter(text), {"name": "company-kb", "description": "Company runbooks. Use for deployments."})
        self.assertFalse((target / ".git").exists(), ".git is left out")
        modes = {p.relative_to(target).as_posix(): p.stat().st_mode & 0o777 for p in [target, *target.rglob("*")]}
        self.assertEqual(modes, {".": 0o755, "SKILL.md": 0o644, "docs": 0o755, "docs/README.md": 0o644,
                                 "scripts": 0o755, "scripts/hello.sh": 0o755})
        self.assertEqual(os.stat(self.skills.staging).st_mode & 0o777, 0o700)
        self.assertEqual(list(self.skills.staging.iterdir()), [])
        self.assertEqual([k.name for k in self.skills.list()], ["company-kb"])

    def test_add_again_replaces(self):
        self.skills.add("company-kb", self.src, "first")
        (self.src / "docs" / "README.md").unlink()
        (self.src / "new.txt").write_text("x")
        self.skills.add("company-kb", self.src, "second")
        target = self.skills.root / "company-kb"
        self.assertEqual(sorted(p.name for p in target.rglob("*")), ["SKILL.md", "docs", "hello.sh", "new.txt", "scripts"])
        self.assertEqual(self.skills.list()[0].description, "second")

    def test_own_skill_md_is_checked_and_kept(self):
        (self.src / "SKILL.md").write_text("---\nname: company-kb\ndescription: >\n  Runbooks and\n  scripts.\n---\nRead docs/README.md first.\n")
        skill = self.skills.add("company-kb", self.src)
        self.assertEqual(skill.description, "Runbooks and scripts.")
        self.assertEqual((self.skills.root / "company-kb" / "SKILL.md").read_text(), (self.src / "SKILL.md").read_text())
        with self.assertRaisesRegex(SkillError, "edit its description instead"):
            self.skills.add("company-kb", self.src, "other")
        with self.assertRaisesRegex(SkillError, "names the skill 'company-kb'; it must be 'other-kb'"):
            self.skills.add("other-kb", self.src)
        (self.src / "SKILL.md").write_text("---\nname: company-kb\n---\n")
        with self.assertRaisesRegex(SkillError, "has no description"):
            self.skills.add("company-kb", self.src)

    def test_refusals(self):
        with self.assertRaisesRegex(SkillError, "give --description"):
            self.skills.add("company-kb", self.src)
        for bad in ["Company", "company_kb", "-kb", "a--b", "x" * 65]:
            with self.subTest(bad=bad), self.assertRaisesRegex(SkillError, "invalid skill name"):
                self.skills.add(bad, self.src, "d")
        os.mkfifo(self.src / "docs" / "pipe")
        with self.assertRaisesRegex(SkillError, "pipe is not a regular file"):
            self.skills.add("company-kb", self.src, "d")
        self.assertFalse((self.skills.root / "company-kb").exists())
        with self.assertRaisesRegex(SkillError, "is not a directory"):
            self.skills.add("company-kb", self.tmp / "missing", "d")

    def test_links_within_the_skill_are_kept_pointing_into_the_copy(self):
        os.symlink("README.md", self.src / "docs" / "latest")  # relative, inside
        os.symlink(self.src / "docs" / "README.md", self.src / "scripts" / "doc")  # absolute, into the source
        os.symlink("../../kb/docs/README.md", self.src / "docs" / "again")  # relative, naming the source directory
        os.symlink("../docs", self.src / "scripts" / "docs")  # a directory
        target = self.skills.root / "company-kb"
        self.assertEqual(self.skills.add("company-kb", self.src, "d").valid, True)
        links = {p.relative_to(target).as_posix(): os.readlink(p) for p in target.rglob("*") if p.is_symlink()}
        self.assertEqual(links, {"docs/latest": "README.md", "docs/again": "README.md",
                                 "scripts/doc": "../docs/README.md", "scripts/docs": "../docs"})
        for link in links:
            self.assertTrue(Path(os.path.realpath(target / link)).is_relative_to(target), link)

    def test_links_out_of_the_skill(self):
        outside = self.tmp / "outside.txt"
        outside.write_text("mine")
        for link, text, refusal in [
            ("rel", "../../outside.txt", "leaves the skill directory; only an absolute link may point outside it"),
            ("abs", str(outside), "is owned by .*, not root|is writable by others"),  # under /tmp, the latter
            ("gone", str(self.tmp / "missing"), "points to nothing"),
        ]:
            with self.subTest(link=link):
                os.symlink(text, self.src / "docs" / link)
                with self.assertRaisesRegex(SkillError, refusal):
                    self.skills.add("company-kb", self.src, "d")
                (self.src / "docs" / link).unlink()
        # Where a link points is judged one step on, with the directories on the way really
        # resolved: `tools/..` goes where tools' target's parent is, not back into docs/.
        os.symlink("/etc", self.src / "docs" / "tools")
        os.symlink("tools/../README.md", self.src / "docs" / "sneaky")
        with self.assertRaisesRegex(SkillError, r"sneaky -> tools/\.\./README\.md leaves the skill directory"):
            self.skills.add("company-kb", self.src, "d")
        (self.src / "docs" / "tools").unlink()
        (self.src / "docs" / "sneaky").unlink()
        if os.getuid() == 0 or os.stat(outside).st_uid == 0:
            self.skipTest("needs to run as a user other than root")
        # Absolute links to what only root can change are kept as they are.
        trusted = next((p for p in ("/etc/hostname", "/etc/passwd") if os.path.isfile(p) and skills_mod.untrusted(Path(os.path.realpath(p))) is None), None)
        if trusted is None:
            self.skipTest("no root-owned file to link to")
        os.symlink(trusted, self.src / "docs" / "host")
        # A link within the skill to that link is fine too: each link is judged by where it points.
        os.symlink("host", self.src / "docs" / "alias")
        self.skills.add("company-kb", self.src, "d")
        installed = self.skills.root / "company-kb" / "docs" / "host"
        self.assertEqual(os.readlink(installed), trusted)
        self.assertEqual(os.readlink(installed.with_name("alias")), "host")
        self.assertTrue(self.skills.list()[0].valid)
        # skill list checks the links again: one added later that goes outside is flagged.
        os.symlink(outside, self.skills.root / "company-kb" / "docs" / "later")
        listed = self.skills.list()[0]
        self.assertFalse(listed.valid)
        self.assertIn("later ->", listed.description)
        self.assertRegex(listed.description, "not root|writable by others")

    def test_remove_and_list_invalid(self):
        self.skills.add("company-kb", self.src, "d")
        (self.skills.root / "stray").mkdir()
        listed = {k.name: k for k in self.skills.list()}
        self.assertFalse(listed["stray"].valid)
        self.assertIn("no SKILL.md", listed["stray"].description)
        self.skills.remove("company-kb")
        self.assertEqual([k.name for k in self.skills.list()], ["stray"])
        with self.assertRaisesRegex(SkillError, "no site skill company-kb"):
            self.skills.remove("company-kb")


class ManagedTest(unittest.TestCase):
    def test_layers_are_valid_yaml_for_node(self):
        """dsh parses patches with js-yaml; the emitted YAML must round-trip through a real parser."""
        plugins = ["mu-dsh-files", "@site/extra"]
        parsed = parse_yaml(managed.defaults_text(parse(), plugins))
        self.assertEqual(parsed, managed.defaults_entries(parse(), plugins))
        self.assertEqual(parsed[2], {"insert": [{"id": "mu-dsh-files", "name": "mu-dsh-files"}, {"id": "@site/extra", "name": "@site/extra"}]})
        self.assertEqual(len(managed.defaults_entries(parse())), 2, "no plugins, no insert row")
        with_skills = parse_yaml(managed.defaults_text(parse(), [], (), "/var/opt/mu-dsh/skills"))
        self.assertEqual(with_skills[-1], {"insert": [{
            "id": "mu-dsh-skills", "name": "@deepseek-ai/dsh-skill-filesystem",
            "config": {"providerName": "mu-dsh-skills", "includeDefaultRoots": False, "bundledSkillDir": "/var/opt/mu-dsh/skills"},
        }]})
        both = parse_yaml(managed.defaults_text(parse(), [], (), "/var/opt/mu-dsh/skills", "/b/skills"))
        self.assertEqual(both[-2], with_skills[-1])
        self.assertEqual(both[-1], {"insert": [{
            "id": "mu-dsh-builtin-skills", "name": "@deepseek-ai/dsh-skill-filesystem",
            "config": {"providerName": "mu-dsh-builtin-skills", "includeDefaultRoots": False, "bundledSkillDir": "/b/skills"},
        }]})
        provider = parsed[0]["config"]["providers"]["mu-dsh"]
        self.assertEqual(provider["baseURL"], "http://127.0.0.1:8401/v1")
        self.assertEqual(provider["apiKeyEnv"], "MUDSH_LLM_KEY")
        self.assertEqual(provider["compat"], {"thinkingFormat": "qwen"})
        self.assertEqual(parsed[1]["config"], {"provider": "mu-dsh", "model": "big"})
        self.assertEqual(parse_yaml(managed.policy_text(parse())), managed.policy_entries(parse()))
        bundle = json.loads(managed.bundle_manifest({"mu-dsh-files": "1.2.3", "@site/extra": "0.1.0"}))
        self.assertEqual(bundle["dsh"], {"bundle": {"patch": "cordis.patch.yml"}})
        self.assertEqual(bundle["dependencies"], {"mu-dsh-files": "1.2.3", "@site/extra": "0.1.0"})

    def test_codex_provider_and_default(self):
        models = codexcatalog.resolve(CodexCatalogTest().codex(), CODEX_CATALOG)
        cfg = parse(CONFIG + "\n[codex]\n")
        parsed = parse_yaml(managed.defaults_text(cfg, [], models))
        providers = parsed[0]["config"]["providers"]
        self.assertEqual(list(providers), ["mu-dsh", "mu-dsh-codex"])
        self.assertEqual(providers["mu-dsh-codex"], {
            "displayName": "ChatGPT (Codex)",
            "api": "openai-responses",
            "baseURL": "http://127.0.0.1:8401/codex/v1",
            "apiKeyEnv": "MUDSH_LLM_KEY",
            "models": models,
        })
        self.assertEqual(parsed[1]["config"], {"provider": "mu-dsh", "model": "big"})
        cfg = parse(CONFIG.replace('default_model = "big"', "") + '\n[codex]\ndefault_model = "gpt-6.2-sol"\n')
        self.assertEqual(managed.defaults_entries(cfg, [], models)[1]["config"], {"provider": "mu-dsh-codex", "model": "gpt-6.2-sol"})

    @unittest.skipUnless(shutil.which("node"), "needs node")
    def test_env_block_parses_like_node(self):
        env = (("HTTPS_PROXY", "http://u:p@proxy:3128"), ("X", 'a "b" #c $D'))
        block = managed.env_block("mudsh-k", env, "http://127.0.0.1:8401")
        out = subprocess.run(
            ["node", "-e", "process.stdout.write(JSON.stringify(require('node:util').parseEnv(require('fs').readFileSync(0,'utf8'))))"],
            input=block, capture_output=True, text=True, check=True,
        ).stdout
        self.assertEqual(json.loads(out), {"MUDSH_LLM_KEY": "mudsh-k", "MUDSH_RELAY_URL": "http://127.0.0.1:8401", **dict(env)})

    def test_yaml_quoting(self):
        value = [{"a: b": "x\n\"y\"", "n": None, "t": True, "e": [], "d": {}, "l": [1, "two", {"k": "v"}]}]
        self.assertEqual(parse_yaml(managed.to_yaml(value)), value)


def parse_yaml(text: str):
    """Parse YAML with js-yaml from the installed dsh if available, else PyYAML."""
    try:
        import yaml  # type: ignore

        return yaml.safe_load(text)
    except ImportError:
        pass
    js_yaml = os.environ.get("MU_DSH_TEST_JS_YAML")
    if not js_yaml:
        raise unittest.SkipTest("no YAML parser available (install PyYAML or set MU_DSH_TEST_JS_YAML)")
    out = subprocess.run(
        ["node", "-e", f"const y=require({json.dumps(js_yaml)});let s='';process.stdin.on('data',d=>s+=d).on('end',()=>console.log(JSON.stringify(y.load(s))))"],
        input=text, capture_output=True, text=True, check=True,
    )
    return json.loads(out.stdout)


class UsersTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.store = UserStore(self.dir / "users.json", self.dir / "users.lock")

    def tearDown(self):
        shutil.rmtree(self.dir)

    def test_add_allocates_ports_and_persists(self):
        u = self.store.add("alice", 20000, "h1", owned=True)
        self.assertEqual((u.port, self.store.add("bob", 20000, "h2", owned=False).port), (20000, 20001))
        self.assertTrue(u.llm_key.startswith("mudsh-"))
        self.assertEqual(oct(os.stat(self.dir / "users.json").st_mode & 0o777), "0o600")
        with self.assertRaises(UserError):
            self.store.add("alice", 20000, "h3", owned=True)
        self.store.set_enabled("alice", False)
        self.store.set_password_hash("alice", "h4")
        self.assertEqual(self.store.load()["alice"], User("alice", 20000, u.llm_key, "h4", True, enabled=False))
        self.assertFalse(self.store.load()["bob"].owned)
        self.store.remove("alice")
        self.assertEqual(list(self.store.load()), ["bob"])

    def test_allocate_port_fills_gaps(self):
        users = {n: User(n, p, "", "", True) for n, p in [("a", 20000), ("b", 20002)]}
        self.assertEqual(allocate_port(users, 20000), 20001)


class FakeRunner:
    """Records shadow-utils commands instead of running them."""

    def __init__(self, codes: dict[str, int] | None = None):
        self.calls: list[tuple[list[str], str | None]] = []
        self.codes = codes or {}

    def __call__(self, cmd, **_kw):
        self.calls.append(cmd)
        return subprocess.CompletedProcess(cmd, self.codes.get(cmd[0], 0), "", "boom")


class AccountsTest(unittest.TestCase):
    def test_create_runs_useradd_only(self):
        run = FakeRunner()
        Accounts(run=run).create("newuser-xyz")
        # No password: useradd leaves it locked, and the web password is mu-dsh's own.
        self.assertEqual(run.calls, [["useradd", "--create-home", "--shell", "/bin/bash", "--comment", "mu-dsh user", "newuser-xyz"]])

    def test_create_refuses_existing_accounts(self):
        run = FakeRunner()
        me = pwd.getpwuid(os.getuid()).pw_name
        for name in (me, "root"):
            with self.subTest(name=name), self.assertRaisesRegex(AccountError, "already exists"):
                Accounts(run=run).create(name)
        self.assertEqual(run.calls, [])

    def test_create_validates_names(self):
        accounts = Accounts(run=FakeRunner())
        for name in ("../evil", "Bob", ""):
            with self.subTest(name=name), self.assertRaises(AccountError):
                accounts.create(name)

    def test_create_reports_useradd_failures(self):
        with self.assertRaisesRegex(AccountError, "useradd failed"):
            Accounts(run=FakeRunner({"useradd": 1})).create("newuser-xyz")

    def test_uid_range_from_login_defs(self):
        with tempfile.TemporaryDirectory() as d:
            defs = Path(d) / "login.defs"
            self.assertEqual(accounts_mod.uid_range(defs), (1000, 60000), "defaults without the file")
            defs.write_text("# comment\nUID_MIN   2000\nUID_MAX\t 3000\nGID_MIN 5\nUID_MAX nonsense\n")
            self.assertEqual(accounts_mod.uid_range(defs), (2000, 3000))

    def test_check_adoptable(self):
        with self.assertRaisesRegex(AccountError, "refusing to manage root"):
            Accounts().check_adoptable("root")
        with self.assertRaisesRegex(AccountError, "no Unix account"):
            Accounts().check_adoptable("no-such-user-xyz")
        me = pwd.getpwuid(os.getuid())
        with tempfile.TemporaryDirectory() as d:
            defs = Path(d) / "login.defs"
            defs.write_text(f"UID_MIN {me.pw_uid + 1}\n")
            with self.assertRaisesRegex(AccountError, "is a system account"):
                Accounts(login_defs=defs).check_adoptable(me.pw_name)
            defs.write_text(f"UID_MIN {me.pw_uid}\nUID_MAX {me.pw_uid}\n")
            accounts = Accounts(login_defs=defs)
            dsh = Path(me.pw_dir) / ".dsh"
            if os.path.lexists(dsh):
                with self.assertRaisesRegex(AccountError, "already has"):
                    accounts.check_adoptable(me.pw_name)
            else:
                privileged = accounts.group_names(accounts.lookup(me.pw_name)) & accounts_mod.PRIVILEGED_GROUPS
                if privileged:
                    with self.assertRaisesRegex(AccountError, "--allow-privileged"):
                        accounts.check_adoptable(me.pw_name)
                self.assertEqual(accounts.check_adoptable(me.pw_name, allow_privileged=True).name, me.pw_name)

    def test_privileged_groups_need_allowing(self):
        accounts = Accounts()
        account = Account("x", 1000, 1000, (1000,), "/nonexistent", "/bin/sh")
        accounts.lookup = lambda name: account
        accounts.group_names = lambda account: {"users", "docker", "sudo"}
        accounts.login_defs = Path("/nonexistent")
        with self.assertRaisesRegex(AccountError, "x is in docker, sudo"):
            accounts.check_adoptable("x")
        self.assertIs(accounts.check_adoptable("x", allow_privileged=True), account)

    def test_delete_skips_missing_accounts_and_refuses_root(self):
        run = FakeRunner()
        Accounts(run=run).delete("no-such-user-xyz")
        self.assertEqual(run.calls, [])
        with self.assertRaises(AccountError):
            Accounts(run=run).delete("root")
        self.assertEqual(run.calls, [])


class FakeAccounts:
    def __init__(self):
        self.log: list[tuple] = []
        self.refuse: str | None = None  # why check_adoptable refuses, if it does
        self.gone: set[str] = set()  # accounts deleted behind mu-dsh's back

    def create(self, name):
        self.log.append(("create", name))

    def delete(self, name):
        self.log.append(("delete", name))

    def check_adoptable(self, name, allow_privileged=False):
        self.log.append(("check_adoptable", name, allow_privileged))
        if self.refuse:
            raise AccountError(self.refuse)
        return self.lookup(name)

    def lookup(self, name):
        if name in self.gone:
            raise AccountError(f"no Unix account named {name!r}")
        return Account(name, 1001, 1001, (1001,), f"/home/{name}", "/bin/bash")


class FakeProvisioner:
    def __init__(self):
        self.deleted: list[str] = []

    def delete_dsh_home(self, account):
        self.deleted.append(account.dsh_home)


class FakePidFile:
    def __init__(self, running: bool):
        self.running = running
        self.reloads = 0

    def request_reload(self) -> bool:
        self.reloads += 1
        return self.running


class UserAdminTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.store = UserStore(self.dir / "users.json", self.dir / "users.lock")
        self.accounts = FakeAccounts()
        self.provisioner = FakeProvisioner()
        self.state_file = StateFile(self.dir / "gateway.json")
        self.said: list[str] = []

    def tearDown(self):
        shutil.rmtree(self.dir)

    def admin(self, running: bool = True) -> UserAdmin:
        self.pid = FakePidFile(running)
        return UserAdmin(
            self.store, self.accounts, self.provisioner, self.pid, self.state_file, say=self.said.append, sleep=lambda _: None
        )

    def test_create_makes_account_and_entry(self):
        admin = self.admin()
        user = admin.create("alice", "pw", 20000)
        self.assertEqual(self.accounts.log, [("create", "alice")])
        self.assertEqual(self.store.load()["alice"], user)
        self.assertTrue(user.owned)
        self.assertTrue(passwords.verify("pw", user.password_hash))
        self.assertEqual(self.pid.reloads, 1)
        with self.assertRaisesRegex(UserError, "already managed"):
            admin.create("alice", "pw", 20000)
        with self.assertRaises(passwords.PasswordError):
            admin.create("bob", "two\nlines", 20000)
        self.assertEqual(len(self.accounts.log), 1, "no second account for a managed name, none for a bad password")

    def test_add_serves_an_existing_account(self):
        admin = self.admin()
        user = admin.add("carol", "pw", 20000, allow_privileged=True)
        self.assertEqual(self.accounts.log, [("check_adoptable", "carol", True)], "nothing created")
        self.assertFalse(user.owned)
        self.assertTrue(passwords.verify("pw", user.password_hash))
        self.accounts.refuse = "dave already has /home/dave/.dsh"
        with self.assertRaisesRegex(AccountError, "already has"):
            admin.add("dave", "pw", 20000)
        self.assertNotIn("dave", self.store.load())
        with self.assertRaisesRegex(UserError, "already managed"):
            admin.add("carol", "pw", 20000)

    def test_delete_waits_for_daemon_then_deletes_account(self):
        admin = self.admin()
        admin.create("alice", "pw", 20000)
        self.state_file.write({"users": {}}, "nonexistent-group")  # the daemon already dropped alice
        admin.delete("alice")
        self.assertEqual(self.accounts.log[-1], ("delete", "alice"))
        self.assertNotIn("alice", self.store.load())
        self.assertEqual(self.provisioner.deleted, [], "userdel takes the home, ~/.dsh included")

    def test_delete_gives_up_waiting(self):
        admin = self.admin()
        admin.release_timeout = 1.0
        admin.create("alice", "pw", 20000)
        self.state_file.write({"users": {"alice": {}}}, "nonexistent-group")  # daemon never releases
        admin.delete("alice")
        self.assertEqual(self.accounts.log[-1], ("delete", "alice"))
        self.assertTrue(any("did not release" in line for line in self.said))

    def test_remove_keeps_the_account_and_deletes_dsh_home(self):
        admin = self.admin()
        admin.add("carol", "pw", 20000)
        admin.add("gone", "pw", 20000)
        self.accounts.gone.add("gone")
        self.state_file.write({"users": {}}, "nonexistent-group")
        admin.remove("carol")
        self.assertNotIn("carol", self.store.load())
        self.assertEqual(self.provisioner.deleted, ["/home/carol/.dsh"])
        self.assertNotIn(("delete", "carol"), self.accounts.log)
        admin.remove("gone")  # an account deleted behind mu-dsh's back still leaves the registry
        self.assertEqual((list(self.store.load()), self.provisioner.deleted), ([], ["/home/carol/.dsh"]))

    def test_verbs_pair_with_who_made_the_account(self):
        admin = self.admin()
        admin.create("alice", "pw", 20000)
        admin.add("carol", "pw", 20000)
        with self.assertRaisesRegex(UserError, "use `user delete`"):
            admin.remove("alice")
        with self.assertRaisesRegex(UserError, "use `user remove`"):
            admin.delete("carol")
        self.assertEqual(sorted(self.store.load()), ["alice", "carol"])
        self.assertEqual(self.provisioner.deleted, [])
        self.assertNotIn(("delete", "carol"), self.accounts.log)

    def test_password_change_needs_no_reload(self):
        admin = self.admin()
        admin.create("alice", "pw", 20000)
        admin.set_password("alice", "pw2")  # an administrator's choice: no length rule
        self.assertTrue(passwords.verify("pw2", self.store.load()["alice"].password_hash))
        self.assertEqual(self.accounts.log, [("create", "alice")], "the Unix account is not involved")
        self.assertEqual(self.pid.reloads, 1)
        with self.assertRaises(UserError):
            admin.set_password("bob", "pw")


class PasswordsTest(unittest.TestCase):
    def test_hash_and_verify(self):
        stored = passwords.hash_password("s3cret pass", n=2**10)
        self.assertTrue(stored.startswith("scrypt$1024$8$1$"))
        self.assertNotEqual(stored, passwords.hash_password("s3cret pass", n=2**10), "salted")
        self.assertTrue(passwords.verify("s3cret pass", stored))
        for wrong in ("s3cret pas", "S3cret pass", ""):
            self.assertFalse(passwords.verify(wrong, stored))
        for broken in ("", "garbage", "bcrypt$1$2$3$4$5", "scrypt$x$8$1$AA==$AA==", "scrypt$1024$8$1$!!$!!"):
            with self.subTest(broken=broken):
                self.assertFalse(passwords.verify("s3cret pass", broken))
        passwords.verify_nothing("anything")

    def test_rules(self):
        self.assertIsNone(passwords.check_new("alice", "long enough"))
        self.assertIn("at least 8", passwords.check_new("alice", "short"))
        self.assertIn("user name", passwords.check_new("alice-long", "Alice-Long"))
        self.assertIn("one line", passwords.check_new("alice", "two\nlines here"))
        self.assertIn("empty", passwords.check_new("alice", ""))
        passwords.check("x")  # what an administrator may set
        for bad in ("", "a\nb", "a\0b", "x" * 1025):
            with self.subTest(bad=bad), self.assertRaises(passwords.PasswordError):
                passwords.check(bad)


class ControlServerTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.store = UserStore(self.dir / "users.json", self.dir / "users.lock")
        self.store.add("alice", 20000, passwords.hash_password("right", n=2**10), owned=True)
        self.store.add("bob", 20000, passwords.hash_password("right", n=2**10), owned=False)
        self.store.set_enabled("bob", False)
        self.workspaces = WorkspaceRequests(Changes())
        self.server = ControlServer(self.dir / "control.sock", self.store, self.workspaces, refusal_delay=0, workspace_timeout=5)
        self.server.start("nonexistent-group")

    def tearDown(self):
        self.server.stop()
        shutil.rmtree(self.dir)

    def ask(self, raw: bytes) -> dict:
        import socket

        with socket.socket(socket.AF_UNIX) as s:
            s.connect(str(self.dir / "control.sock"))
            s.sendall(raw)
            return json.loads(s.makefile().readline())

    def test_only_managed_enabled_users_sign_in(self):
        def ask(user, password):
            return self.ask(json.dumps({"user": user, "password": password}).encode() + b"\n")["ok"]

        self.assertTrue(ask("alice", "right"))
        self.assertFalse(ask("alice", "wrong"))
        self.assertFalse(ask("bob", "right"))  # disabled
        self.assertFalse(ask("root", "right"))  # not managed
        self.assertFalse(ask("alice", ""))
        self.assertFalse(ask("alice", "right" + "x" * 5000))
        self.assertEqual(oct(os.stat(self.dir / "control.sock").st_mode & 0o777), "0o660")

    def test_refusals_wait(self):
        waits = []
        self.server.sleep = waits.append
        self.server.refusal_delay = 2.0
        self.assertTrue(self.server.check("alice", "right"))
        self.assertEqual(waits, [])
        for user, password in (("alice", "wrong"), ("bob", "right"), ("nobody", "x")):
            self.assertFalse(self.server.check(user, password))
        self.assertEqual(waits, [2.0, 2.0, 2.0])

    def test_change_password(self):
        def change(user, current, new):
            raw = json.dumps({"op": "change_password", "user": user, "password": current, "new_password": new})
            return self.ask(raw.encode() + b"\n")

        self.assertEqual(change("alice", "wrong", "new-password"), {"ok": False, "error": "The current password is wrong."})
        self.assertEqual(change("alice", "right", "short"), {"ok": False, "error": "The password must have at least 8 characters."})
        self.assertIn("differ", change("alice", "right", "right")["error"])
        self.assertIn("one line", change("alice", "right", "two\nlines")["error"])
        self.assertFalse(change("bob", "right", "new-password")["ok"])  # disabled
        self.assertTrue(passwords.verify("right", self.store.load()["alice"].password_hash), "refusals change nothing")
        self.assertEqual(change("alice", "right", "new-password"), {"ok": True})
        self.assertTrue(passwords.verify("new-password", self.store.load()["alice"].password_hash))
        self.assertTrue(self.ask(json.dumps({"user": "alice", "password": "new-password"}).encode() + b"\n")["ok"])

    def test_workspace_requests_wait_for_the_daemon(self):
        import threading

        seen = []

        def daemon_loop():  # what Daemon.carry_out does, minus the supervisor
            while len(seen) < 2:
                for request in self.workspaces.take():
                    seen.append((request.user, request.action))
                    request.finish("not running" if request.action == "reset" else None)
                time.sleep(0.01)

        thread = threading.Thread(target=daemon_loop)
        thread.start()

        def ask(user, action):
            return self.ask(json.dumps({"op": "workspace", "user": user, "action": action}).encode() + b"\n")

        self.assertEqual(ask("alice", "recover"), {"ok": True})
        self.assertEqual(ask("alice", "reset"), {"ok": False, "error": "not running"})
        thread.join(5)
        self.assertEqual(seen, [("alice", "recover"), ("alice", "reset")])
        # Refused before reaching the daemon.
        self.assertFalse(ask("bob", "restart")["ok"])
        self.assertFalse(ask("root", "restart")["ok"])
        self.assertIn("unknown action", ask("alice", "format")["error"])
        self.assertEqual(self.workspaces.take(), [])

    def test_ask_reports_a_stopped_daemon(self):
        from control import controlserver

        with self.assertRaisesRegex(ConnectionError, "not running"):
            controlserver.ask(self.dir / "missing.sock", {"op": "workspace"})

    def test_malformed_requests_are_refused(self):
        for raw in (b"not json\n", b"[]\n", b'{"user": 1, "password": "right"}\n'):
            with self.subTest(raw=raw):
                self.assertEqual(self.ask(raw), {"ok": False})


# Stands in for `dsh --profile <p> [--from-default-profile <t>] --dump-default-config`, which
# creates a profile from dsh's template and, like dsh, refuses a directory that already exists.
FAKE_DSH = (
    sys.executable, "-c",
    "import json, os, sys; a = sys.argv; p = a[2]; t = a[a.index('--from-default-profile') + 1] if '--from-default-profile' in a else p;"
    "d = os.path.join(os.environ['DSH_HOME'], 'profiles', p); os.makedirs(d);"
    "json.dump({'name': 'dsh-profile-' + p, 'dsh': {'profile': {'bundles':"
    " ['@deepseek-ai/dsh-base', '@deepseek-ai/dsh-' + t]}}}, open(os.path.join(d, 'package.json'), 'w'))",
)


class UserFilesTest(unittest.TestCase):
    """Runs the real helper as the invoking user against a fake home."""

    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        me = pwd.getpwuid(os.getuid())
        self.account = Account(me.pw_name, me.pw_uid, me.pw_gid, (me.pw_gid,), str(self.home), "/bin/sh")
        self.dsh = self.home / ".dsh"
        self.manifest = self.dsh / "profiles" / "web" / "package.json"
        self.provisioner = Provisioner()

    def tearDown(self):
        shutil.rmtree(self.home)

    def apply(self, key="mudsh-key1", env=(("HTTPS_PROXY", "http://proxy:3128"),), recovery=False, reset=False):
        self.provisioner.apply(Provision(
            account=self.account,
            env_block=managed.env_block(key, env),
            home_patch=managed.policy_text(parse()),
            dsh=FAKE_DSH,
            env=(("DSH_HOME", str(self.dsh)), ("PATH", "/usr/bin:/bin")),
            recovery=recovery,
        ), reset=reset)

    def test_recovery_rebuilds_its_profile_and_disables_refused_env_lines(self):
        self.apply()
        web_patch = self.dsh / "profiles" / "web" / "cordis.patch.yml"
        web_patch.write_text("- id: broken\n")
        (self.dsh / ".env").write_text("FOO=1\nPATH=/evil\nexport dsh_debug=1\nHTTPS_PROXY=http://mine:1\n")
        recovery = self.dsh / "profiles" / managed.RECOVERY_PROFILE
        for _ in range(2):  # rebuilt each time, although dsh refuses an existing directory
            (recovery / "leftover").parent.mkdir(parents=True, exist_ok=True)
            (recovery / "leftover").write_text("x")
            self.apply(recovery=True)
            self.assertFalse((recovery / "leftover").exists())
        self.assertEqual(self.bundles(managed.RECOVERY_PROFILE), ["@deepseek-ai/dsh-base", "@deepseek-ai/dsh-web", "mu-dsh-defaults"])
        self.assertEqual(web_patch.read_text(), "- id: broken\n", "recovery must not touch the user's settings")
        env = (self.dsh / ".env").read_text()
        self.assertIn("\nFOO=1\n", env)
        self.assertIn("# mu-dsh recovery disabled this line; dsh refuses PATH in .env: PATH=/evil\n", env)
        self.assertIn("dsh refuses dsh_debug in .env: export dsh_debug=1\n", env)
        self.assertIn("\nHTTPS_PROXY=http://mine:1\n", env, "proxies are allowed in ~/.dsh/.env")
        self.apply(recovery=True)
        self.assertEqual((self.dsh / ".env").read_text(), env, "disabling is idempotent")

    def test_reset_sets_the_web_settings_aside(self):
        self.apply()
        web_patch = self.dsh / "profiles" / "web" / "cordis.patch.yml"
        web_patch.write_text("- id: broken\n")
        self.apply(reset=True)
        self.assertEqual(web_patch.read_text(), "[]\n")
        backups = list(web_patch.parent.glob("cordis.patch.yml.bak-*"))
        self.assertEqual([b.read_text() for b in backups], ["- id: broken\n"])
        self.apply()
        self.assertEqual(web_patch.read_text(), "[]\n")

    def bundles(self, profile="web"):
        manifest = self.dsh / "profiles" / profile / "package.json"
        return json.loads(manifest.read_text())["dsh"]["profile"]["bundles"]

    def test_creates_profiles_and_lists_bundle(self):
        self.apply()
        self.assertEqual(self.bundles("web"), ["@deepseek-ai/dsh-base", "@deepseek-ai/dsh-web", "mu-dsh-defaults"])
        self.assertEqual(self.bundles("headless"), ["@deepseek-ai/dsh-base", "@deepseek-ai/dsh-headless", "mu-dsh-defaults"])
        self.assertEqual(oct(os.stat(self.dsh).st_mode & 0o777), "0o700")

    def test_profiles_without_base_are_left_alone(self):
        minimal = self.dsh / "profiles" / "sdk-minimal"
        minimal.mkdir(parents=True)
        text = json.dumps({"dsh": {"profile": {"bundles": ["@deepseek-ai/dsh-sdk-minimal"]}}})
        (minimal / "package.json").write_text(text)
        (self.dsh / "profiles" / "broken").mkdir()
        (self.dsh / "profiles" / "broken" / "package.json").write_text("{not json")
        self.apply()
        self.assertEqual((minimal / "package.json").read_text(), text)
        self.assertEqual((self.dsh / "profiles" / "broken" / "package.json").read_text(), "{not json")

    def test_bundle_goes_below_the_users_own_bundles(self):
        self.apply()
        manifest = json.loads(self.manifest.read_text())
        manifest["dsh"]["profile"]["bundles"] = ["@deepseek-ai/dsh-base", "mu-dsh-defaults", "@deepseek-ai/dsh-web", "my-bundle"]
        manifest["dependencies"] = {"my-bundle": "1.0.0"}
        self.manifest.write_text(json.dumps(manifest))
        self.apply()
        self.assertEqual(self.bundles(), ["@deepseek-ai/dsh-base", "@deepseek-ai/dsh-web", "mu-dsh-defaults", "my-bundle"])
        self.assertEqual(json.loads(self.manifest.read_text())["dependencies"], {"my-bundle": "1.0.0"})

    def test_env_block_on_top_keeps_user_lines(self):
        self.dsh.mkdir()
        (self.dsh / ".env").write_text("MY_VAR=1\nHTTPS_PROXY=http://mine:8080\n")
        self.apply()
        first = (self.dsh / ".env").read_text()
        self.assertTrue(first.startswith(managed.ENV_BEGIN))
        self.assertTrue(first.endswith("MY_VAR=1\nHTTPS_PROXY=http://mine:8080\n"), "user lines must follow, so they win")
        self.assertIn("HTTPS_PROXY='http://proxy:3128'\n", first)
        self.apply()
        self.assertEqual((self.dsh / ".env").read_text(), first)
        self.apply(key="mudsh-key2", env=())
        env = (self.dsh / ".env").read_text()
        self.assertNotIn("key1", env)
        self.assertNotIn("proxy:3128", env)
        self.assertEqual(env.count(managed.ENV_BEGIN), 1)

    def test_old_block_at_the_end_moves_to_the_top(self):
        self.dsh.mkdir()
        (self.dsh / ".env").write_text(f"MY_VAR=1\n\n{managed.ENV_BEGIN}\nMUDSH_LLM_KEY=old\n{managed.ENV_END}\n")
        self.apply()
        env = (self.dsh / ".env").read_text()
        self.assertTrue(env.startswith(managed.ENV_BEGIN))
        self.assertIn("MY_VAR=1", env)
        self.assertNotIn("=old", env)

    def test_delete_dsh_home_takes_only_dsh(self):
        self.apply()
        outside = self.home / "notes.txt"
        outside.write_text("mine")
        (self.dsh / "link-out").symlink_to(outside)
        (self.home / "projects").mkdir()
        self.provisioner.delete_dsh_home(self.account)
        self.assertFalse(os.path.lexists(self.dsh))
        self.assertEqual((outside.read_text(), sorted(p.name for p in self.home.iterdir())), ("mine", ["notes.txt", "projects"]))
        self.provisioner.delete_dsh_home(self.account)  # nothing left: fine

    def test_home_patch_is_policy(self):
        self.apply()
        home_patch = self.dsh / "cordis.patch.yml"
        self.assertEqual(home_patch.read_text(), managed.policy_text(parse()))
        home_patch.write_text("- id: mine\n")
        self.apply()
        self.assertEqual(home_patch.read_text(), managed.policy_text(parse()))
        self.assertEqual(sorted(p.name for p in self.dsh.glob("cordis.patch.yml*")), ["cordis.patch.yml"])


class SiteLayersTest(unittest.TestCase):
    """The plugins come from a copy of the source tree's plugins/, as install.sh makes it."""

    FILES = ROOT / "plugins" / "mu-dsh-files"

    def setUp(self):
        self.root = Path(tempfile.mkdtemp()) / "dsh"
        self.root.mkdir()
        self.plugins = self.root.parent / "plugins"
        self.install(self.FILES)

    def tearDown(self):
        shutil.rmtree(self.root.parent)

    def install(self, source: Path, as_dir: str | None = None) -> Path:
        target = self.plugins / (as_dir or source.name)
        target.mkdir(parents=True)
        shutil.copy(source / "package.json", target / "package.json")
        shutil.copytree(source / "lib", target / "lib")
        return target

    def fake_plugin(self, directory: str, name: str, version: str = "0.1.0") -> Path:
        target = self.plugins / directory
        (target / "lib").mkdir(parents=True)
        (target / "package.json").write_text(json.dumps({"name": name, "version": version}))
        (target / "lib" / "index.js").write_text(f"export const name = {json.dumps(name)}\n")
        return target

    def sites(self) -> SiteLayers:
        return SiteLayers(self.root, self.plugins)

    def bundle(self) -> dict:
        return json.loads((self.root / "node_modules" / "mu-dsh-defaults" / "package.json").read_text())

    def test_writes_bundle(self):
        self.sites().write(parse())
        bundle = self.root / "node_modules" / "mu-dsh-defaults"
        self.assertEqual(self.bundle()["name"], "mu-dsh-defaults")
        self.assertEqual((bundle / "cordis.patch.yml").read_text(), managed.defaults_text(parse(), ["mu-dsh-files"]))
        for path in (self.root, bundle.parent, bundle, bundle / "package.json", bundle / "cordis.patch.yml"):
            self.assertTrue(os.stat(path).st_mode & 0o004, f"{path} must be world-readable")

    def test_lists_the_shipped_skills_that_apply(self):
        sites = SiteLayers(self.root, self.plugins, None, ROOT / "skills")
        skills = self.root / "node_modules" / "mu-dsh-defaults" / "skills"
        off = sites.write(parse())
        self.assertFalse(skills.exists())
        on = sites.write(parse(), (), ["generate-image"])
        self.assertNotEqual(on.digest, off.digest, "listing it restarts every user's dsh")
        script = (skills / "generate-image" / "generate-image.mjs").read_bytes()
        self.assertEqual(script, (ROOT / "skills" / "generate-image" / "generate-image.mjs").read_bytes())
        skill_md = (skills / "generate-image" / "SKILL.md").read_text()
        self.assertIn('/opt/node/bin/node "<base directory>/generate-image.mjs"', skill_md, "with the configured node")
        for name in ("SKILL.md", "generate-image.mjs"):
            self.assertTrue(os.stat(skills / "generate-image" / name).st_mode & 0o004)
        patch = parse_yaml((skills.parent / "cordis.patch.yml").read_text())
        self.assertEqual(patch[-1]["insert"][0]["config"]["bundledSkillDir"], str(skills))
        self.assertEqual(sites.write(parse()).digest, off.digest)
        self.assertFalse(skills.exists(), "gone with the sign-in")
        with self.assertRaisesRegex(SiteLayerError, "nope/SKILL.md is missing"):
            sites.write(parse(), (), ["nope"])

    def test_installs_the_plugins_the_bundle_mounts(self):
        self.fake_plugin("extra", "@site/extra", "2.0.0")
        self.sites().write(parse())
        plugin = self.root / "node_modules" / "mu-dsh-files"
        manifest = json.loads((plugin / "package.json").read_text())
        self.assertEqual(manifest["name"], "mu-dsh-files")
        self.assertIn("client", manifest["dsh"])
        for name in ("lib/index.js", "lib/client.js"):
            self.assertEqual((plugin / name).read_text(), (self.FILES / name).read_text())
            self.assertTrue(os.stat(plugin / name).st_mode & 0o004)
        self.assertTrue((self.root / "node_modules" / "@site" / "extra" / "lib" / "index.js").is_file())
        rows = parse_yaml((self.root / "node_modules" / "mu-dsh-defaults" / "cordis.patch.yml").read_text())
        self.assertIn({"insert": [{"id": "@site/extra", "name": "@site/extra"}, {"id": "mu-dsh-files", "name": "mu-dsh-files"}]}, rows)
        self.assertEqual(self.bundle()["dependencies"], {"@site/extra": "2.0.0", "mu-dsh-files": manifest["version"]})

    def test_removes_files_an_older_plugin_had(self):
        stale = self.root / "node_modules" / "mu-dsh-files" / "lib" / "old" / "chunk.js"
        stale.parent.mkdir(parents=True)
        stale.write_text("old")
        self.sites().write(parse())
        self.assertFalse(stale.parent.exists())
        self.assertTrue((self.root / "node_modules" / "mu-dsh-files" / "lib" / "client.js").exists())

    def test_removes_a_plugin_no_longer_shipped_and_nothing_else(self):
        extra = self.fake_plugin("extra", "@site/extra")
        self.sites().write(parse())
        foreign = self.root / "node_modules" / "not-ours"
        foreign.mkdir()
        shutil.rmtree(extra)
        self.sites().write(parse())
        self.assertFalse((self.root / "node_modules" / "@site").exists())
        self.assertTrue(foreign.is_dir(), "a package mu-dsh did not install stays")
        self.assertEqual(self.bundle()["dependencies"], {"mu-dsh-files": json.loads((self.FILES / "package.json").read_text())["version"]})
        rows = parse_yaml((self.root / "node_modules" / "mu-dsh-defaults" / "cordis.patch.yml").read_text())
        self.assertIn({"insert": [{"id": "mu-dsh-files", "name": "mu-dsh-files"}]}, rows)

    def test_mounts_nothing_without_plugins(self):
        shutil.rmtree(self.plugins / "mu-dsh-files")
        self.sites().write(parse())
        self.assertEqual(self.bundle()["dependencies"], {})
        self.assertEqual((self.root / "node_modules" / "mu-dsh-defaults" / "cordis.patch.yml").read_text(), managed.defaults_text(parse()))

    def test_refuses_a_broken_install(self):
        shutil.rmtree(self.plugins)
        with self.assertRaisesRegex(SiteLayerError, "plugins is missing; reinstall"):
            self.sites().write(parse())
        self.plugins.mkdir()
        (self.plugins / "unbuilt").mkdir()
        with self.assertRaisesRegex(SiteLayerError, "unbuilt/package.json is missing"):
            self.sites().write(parse())
        (self.plugins / "unbuilt" / "package.json").write_text('{"name": "unbuilt", "version": "1.0.0"}')
        with self.assertRaisesRegex(SiteLayerError, "unbuilt/lib holds no built code"):
            self.sites().write(parse())

    def test_refuses_package_names_that_are_not_plugins(self):
        for name in ("../escape", "mu-dsh-defaults", "Upper", "@scope/../x"):
            plugins = self.plugins / "bad"
            shutil.rmtree(plugins, ignore_errors=True)
            self.fake_plugin("bad", name)
            with self.assertRaisesRegex(SiteLayerError, "cannot be a plugin's package name"):
                self.sites().write(parse())
        shutil.rmtree(self.plugins / "bad")
        self.fake_plugin("copy", "mu-dsh-files")
        with self.assertRaisesRegex(SiteLayerError, "a second plugin named mu-dsh-files"):
            self.sites().write(parse())

    def test_digest_follows_content(self):
        sites = self.sites()
        first = sites.write(parse()).digest
        self.assertEqual(sites.write(parse()).digest, first)
        self.assertNotEqual(sites.write(parse(CONFIG.replace('default_model = "big"', 'default_model = "small"'))).digest, first)

    def test_digest_follows_the_plugins(self):
        first = self.sites().write(parse()).digest
        (self.plugins / "mu-dsh-files" / "lib" / "client.js").write_text("changed")
        second = self.sites().write(parse()).digest
        self.assertNotEqual(second, first)
        self.fake_plugin("extra", "extra")
        self.assertNotEqual(self.sites().write(parse()).digest, second)


class DshInstallerTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "needs node")
    def test_check_node(self):
        node = os.path.realpath(shutil.which("node"))
        self.assertRegex(dshinstall.check_node(node), r"^\d+\.\d+\.\d+$")
        with self.assertRaisesRegex(InstallError, "is not an executable file"):
            dshinstall.check_node("/nonexistent/node")
        with self.assertRaisesRegex(InstallError, "does not run"):
            dshinstall.check_node("/bin/false")
        with tempfile.TemporaryDirectory() as d:
            old = Path(d) / "node"
            old.write_text("#!/bin/sh\necho 22.9.0\n")
            old.chmod(0o755)
            with self.assertRaisesRegex(InstallError, "is Node.js 22.9.0; mu-dsh needs 23.6"):
                dshinstall.check_node(str(old))

    def test_launcher_runs_the_current_dsh_on_the_configured_node(self):
        with tempfile.TemporaryDirectory() as d:
            installer = DshInstaller(Path(d) / "dsh", Path(d) / "cache")
            installer.write_launcher("1.2.3", "/opt/my node/bin/node")
            text = installer.launcher.read_text()
            entry = installer.entry_script("1.2.3")
            self.assertIn(f"exec '/opt/my node/bin/node' '{entry}' \"$@\"\n", text)
            self.assertEqual(oct(installer.launcher.stat().st_mode & 0o777), "0o755")
            fake_node = Path(d) / "node"
            fake_node.write_text('#!/bin/sh\necho "ran $1 with $2 $3"; command -v node\n')
            fake_node.chmod(0o755)
            installer.write_launcher("1.2.3", str(fake_node))
            out = subprocess.run([str(installer.launcher), "a b", "c"], capture_output=True, text=True, check=True).stdout
            self.assertEqual(out, f"ran {entry} with a b c\n{fake_node}\n", "node's directory comes first on PATH")


class SpecBuilderTest(unittest.TestCase):
    class FakeHostNames:
        def authorities(self):
            return ["10.0.0.5", "gw"]

    def build(self, cfg, mode="normal"):
        from control.dshinstall import DshInstaller

        me = pwd.getpwuid(os.getuid())
        account = Account("alice", me.pw_uid, me.pw_gid, (), "/home/alice", "/bin/bash")
        builder = supervisor.SpecBuilder(DshInstaller(Path("/opt/dsh"), Path("/tmp")), self.FakeHostNames())
        return builder.build(cfg, User("alice", 20000, "k", "", True), account, "/usr/bin/node", Layers(digest="d"), mode)

    def test_recovery_runs_the_recovery_profile_from_dsh_home(self):
        normal = self.build(parse())
        recovery = self.build(parse(), mode="recovery")
        self.assertEqual(normal.cwd, "/home/alice")
        self.assertEqual(recovery.argv[2:4], ("--profile", managed.RECOVERY_PROFILE))
        self.assertEqual(recovery.cwd, "/home/alice/.dsh")
        self.assertTrue(recovery.provision.recovery)
        self.assertNotEqual(normal, recovery, "switching modes must restart dsh")

    def test_runs_the_web_profile_with_policy_in_the_home_patch(self):
        spec = self.build(parse())
        self.assertEqual(spec.argv[2:4], ("--profile", "web"))
        self.assertNotIn("--patch", spec.argv)
        self.assertEqual(spec.provision.home_patch, managed.policy_text(parse()))
        self.assertEqual(spec.provision.dsh, spec.argv[:2])

    def test_env_goes_to_dotenv_or_launch_environment(self):
        spec = self.build(parse())
        env = dict(spec.env)
        self.assertEqual(env["NODE_EXTRA_CA_CERTS"], "/etc/ssl/corp.pem")
        self.assertEqual(env["DSH_HOME"], "/home/alice/.dsh")
        self.assertNotIn("HTTPS_PROXY", env)
        self.assertIn("HTTPS_PROXY='http://proxy.example:3128'", spec.provision.env_block)
        self.assertIn("MUDSH_LLM_KEY=k\n", spec.provision.env_block)
        self.assertNotIn("NODE_EXTRA_CA_CERTS", spec.provision.env_block)

    def test_public_url_sets_one_trusted_host(self):
        argv = self.build(parse()).argv
        self.assertIn("--public-url", argv)
        self.assertEqual(argv[argv.index("--trusted-host") + 1], "gw.example")
        self.assertEqual(argv.count("--trusted-host"), 1)

    def test_every_public_url_host_is_trusted(self):
        cfg = parse(CONFIG.replace('"http://gw.example:8080/"', '["https://dream.example/mu-dsh", "http://gw.example:8080/mu-dsh"]'))
        argv = self.build(cfg).argv
        self.assertEqual(argv[argv.index("--public-url") + 1], "https://dream.example/mu-dsh/u/alice/", "the main one is advertised")
        self.assertEqual(argv.count("--public-url"), 1)
        self.assertEqual([argv[i + 1] for i, a in enumerate(argv) if a == "--trusted-host"], ["dream.example", "gw.example"])

    def test_public_url_path_prefixes_dsh_public_url(self):
        argv = self.build(parse(CONFIG.replace('"http://gw.example:8080/"', '"https://example.com/dsh"'))).argv
        self.assertEqual(argv[argv.index("--public-url") + 1], "https://example.com/dsh/u/alice/")
        self.assertEqual(argv[argv.index("--trusted-host") + 1], "example.com")

    def test_without_public_url_trusts_own_names(self):
        argv = self.build(parse(CONFIG.replace('public_url = "http://gw.example:8080/"', ""))).argv
        self.assertNotIn("--public-url", argv)
        self.assertEqual([argv[i + 1] for i, a in enumerate(argv) if a == "--trusted-host"], ["10.0.0.5", "gw"])


class FakeProc:
    """Stands in for subprocess.Popen: prints the dsh URL line, then runs until ended."""

    _next_pid = 1000

    def __init__(self, token: str, lines: list[str] | None = None):
        FakeProc._next_pid += 1
        self.pid = FakeProc._next_pid
        self.returncode = None
        if lines is None:
            lines = [f"dsh web: http://gw/u/alice/?token={token}"]
        self.stdout = [f"{line}\n".encode() for line in lines]

    def poll(self):
        return self.returncode


class FakeLauncher:
    def __init__(self):
        self.started: list[FakeProc] = []
        self.stopped: list[FakeProc] = []
        self.fail_next = False
        self.output: list[str] | None = None
        self.resets: list[bool] = []

    def start(self, spec, reset=False):
        self.resets.append(reset)
        if self.fail_next:
            self.fail_next = False
            raise OSError("exec failed")
        proc = FakeProc(token=f"tok{len(self.started)}", lines=self.output)
        self.started.append(proc)
        return proc

    def stop(self, procs, timeout=0):
        for proc in procs:
            proc.returncode = -15
            self.stopped.append(proc)


class SupervisorTest(unittest.TestCase):
    def setUp(self):
        self.now = 0.0
        self.launcher = FakeLauncher()
        self.changes = Changes()
        self.sup = supervisor.Supervisor(self.launcher, self.changes, clock=lambda: self.now)
        me = pwd.getpwuid(os.getuid())
        self.account = Account("alice", me.pw_uid, me.pw_gid, (), "/tmp", "/bin/sh")

    def spec(self, key: str = "k") -> supervisor.Spec:
        provision = Provision(account=self.account, env_block=managed.env_block(key), home_patch="", dsh=(), env=())
        return supervisor.Spec(provision=provision, argv=("dsh",), cwd="/tmp", layers="d")

    def settle(self) -> None:
        for inst in self.sup.instances.values():
            if inst.reader is not None:
                inst.reader.join(timeout=5)

    def test_token_from_line(self):
        self.assertEqual(supervisor.token_from_line("dsh web: http://gw/u/alice/?token=abc_-1"), "abc_-1")
        self.assertIsNone(supervisor.token_from_line("dsh web: http://gw/u/alice/"))
        self.assertIsNone(supervisor.token_from_line("something else"))

    def test_start_captures_token(self):
        self.sup.apply({"alice": self.spec()})
        self.sup.tick()
        self.settle()
        self.assertEqual(self.sup.snapshot()["alice"], {"up": True, "token": "tok0", "error": None, "mode": "normal"})
        self.assertTrue(self.changes.take())

    def test_crash_restarts_with_backoff(self):
        self.sup.apply({"alice": self.spec()})
        self.sup.tick()
        self.settle()
        for expected_delay in (1.0, 2.0, 4.0):
            self.launcher.started[-1].returncode = 1  # crash soon after start
            self.now += 5
            started = len(self.launcher.started)
            self.sup.tick()
            self.assertFalse(self.sup.snapshot()["alice"]["up"])
            self.assertIn("exited with status 1", self.sup.snapshot()["alice"]["error"])
            self.now += expected_delay - 0.1
            self.sup.tick()
            self.assertEqual(len(self.launcher.started), started, "restarted before its backoff elapsed")
            self.now += 0.1
            self.sup.tick()
            self.settle()
            self.assertEqual(len(self.launcher.started), started + 1)
        self.assertEqual(self.sup.snapshot()["alice"], {"up": True, "token": "tok3", "error": None, "mode": "normal"})

    def test_crash_reports_dsh_error(self):
        self.launcher.output = [
            "file:///opt/dsh/lib/index.js:3998",
            "Error: dsh: failed to parse overlay /home/alice/.dsh/profiles/web/cordis.patch.yml: YAMLException: bad",
            " 2 |   config: [oops",
            "    at parsePatchList (file:///opt/dsh/lib/index.js:3998:9)",
            "",
            "Node.js v26.13.0",
        ]
        self.sup.apply({"alice": self.spec()})
        self.sup.tick()
        self.launcher.started[-1].returncode = 1
        self.now += 1
        self.sup.tick()
        error = self.sup.snapshot()["alice"]["error"]
        self.assertTrue(error.startswith("exited with status 1 after 1s:\nError: dsh: failed to parse overlay"), error)
        self.assertIn("config: [oops", error)
        self.assertNotIn("parsePatchList", error)

    def test_error_summary_without_error_line_keeps_the_tail(self):
        lines = [f"line {i}" for i in range(30)]
        self.assertEqual(supervisor.error_summary(lines).splitlines(), lines[-supervisor.ERROR_LINES:])

    def test_restart_skips_backoff_and_can_reset_once(self):
        self.sup.apply({"alice": self.spec()})
        self.sup.tick()
        self.settle()
        self.launcher.started[-1].returncode = 1
        self.now += 1
        self.sup.tick()  # crashed: next start backs off
        self.assertEqual(len(self.launcher.started), 1)
        self.sup.restart("alice", reset=True)
        self.assertIsNone(self.sup.snapshot()["alice"]["error"])
        self.sup.tick()
        self.settle()
        self.assertEqual(len(self.launcher.started), 2, "restart starts at once")
        self.sup.restart("alice")
        self.assertEqual(self.launcher.stopped[-1], self.launcher.started[1], "restart stops the running dsh")
        self.sup.tick()
        self.assertEqual(self.launcher.resets, [False, True, False])
        self.assertEqual(self.sup.snapshot()["alice"]["mode"], "normal")
        with self.assertRaises(KeyError):
            self.sup.restart("nobody")

    def test_exec_failure_backs_off(self):
        self.launcher.fail_next = True
        self.sup.apply({"alice": self.spec()})
        self.sup.tick()
        self.assertEqual(self.sup.snapshot()["alice"]["error"], "exec failed")
        self.sup.tick()
        self.assertEqual(self.launcher.started, [])
        self.now += 1
        self.sup.tick()
        self.assertEqual(len(self.launcher.started), 1)

    def test_changed_spec_restarts_and_removed_user_stops(self):
        self.sup.apply({"alice": self.spec("k1")})
        self.sup.tick()
        first = self.launcher.started[0]
        self.sup.apply({"alice": self.spec("k1")})
        self.assertEqual(self.launcher.stopped, [], "an unchanged spec must not restart")
        self.sup.apply({"alice": self.spec("k2")})
        self.assertEqual(self.launcher.stopped, [first])
        self.sup.tick()
        self.assertEqual(len(self.launcher.started), 2)
        self.sup.apply({})
        self.assertEqual(self.launcher.stopped[-1], self.launcher.started[1])
        self.assertEqual(self.sup.snapshot(), {})


class StateTest(unittest.TestCase):
    def test_render_and_write(self):
        cfg = parse()
        users = {"alice": User("alice", 20000, "k", "h", True)}
        status = {"alice": {"up": True, "token": "t", "error": None, "mode": "recovery"}}
        payload = state.render(cfg, users, "sec", "/run/mu-dsh/control.sock", status)
        self.assertEqual(
            payload["users"]["alice"],
            {"port": 20000, "llm_key": "k", "enabled": True, "up": True, "token": "t", "error": None, "mode": "recovery"},
        )
        self.assertEqual(payload["control_socket"], "/run/mu-dsh/control.sock")
        self.assertNotIn('"h"', json.dumps(payload), "the password hash stays in root-only users.json")
        self.assertEqual(payload["relay"]["upstream"], "https://llm.example/v1")
        self.assertEqual(payload["node"], "/opt/node/bin/node", "the gateway runs on the configured node")
        self.assertIsNone(payload["relay"]["codex"])
        self.assertEqual((payload["gateway"]["base_path"], payload["gateway"]["trusted_proxies"]), ("", []))
        self.assertEqual(payload["gateway"]["public_urls"], ["http://gw.example:8080"])
        proxied = parse(CONFIG.replace('"http://gw.example:8080/"', '"https://example.com/dsh"\ntrusted_proxies = ["127.0.0.1"]'))
        gw = state.render(proxied, users, "sec", "/s", status)["gateway"]
        self.assertEqual((gw["public_url"], gw["base_path"], gw["trusted_proxies"]), ("https://example.com/dsh", "/dsh", ["127.0.0.1"]))
        with_codex = state.render(parse(CONFIG + "\n[codex]\n"), users, "sec", "/s", status, "/var/lib/mu-dsh-gateway/codex.json")
        self.assertEqual(with_codex["relay"]["codex"], {
            "upstream": "https://chatgpt.com/backend-api", "credentials": "/var/lib/mu-dsh-gateway/codex.json",
            "responses": True, "image_model": None,
        })
        images_only = state.render(parse(), users, "sec", "/s", status, "/g/codex.json", "gpt-6-luna")
        self.assertEqual(images_only["relay"]["codex"], {
            "upstream": "https://chatgpt.com/backend-api", "credentials": "/g/codex.json", "responses": False, "image_model": "gpt-6-luna",
        })
        with tempfile.TemporaryDirectory() as d:
            state_file = StateFile(Path(d) / "gateway.json")
            state_file.write(payload, "nonexistent-group")
            self.assertEqual(state_file.read(), payload)
            self.assertEqual(oct(os.stat(state_file.path).st_mode & 0o777), "0o640")
            secret = SessionSecret(Path(d) / "secret")
            self.assertEqual(secret.get(), secret.get())


class CodexSignInTest(unittest.TestCase):
    """`mu-dsh codex ...` drives the gateway's own tool; unprivileged here, so it runs as us."""

    SCRIPT = ROOT / "gateway" / "src" / "codexcli.ts"

    @staticmethod
    def access(claims: dict) -> str:
        part = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
        return f"e30.{part}.sig"

    def run_captured(self, sign_in: codexauth.CodexSignIn, command: str) -> tuple[int, str]:
        """Run with fd 1 redirected, since the tool writes straight to the terminal."""
        with tempfile.TemporaryFile("w+") as out:
            saved = os.dup(1)
            sys.stdout.flush()
            os.dup2(out.fileno(), 1)
            try:
                status = sign_in.run(command, "node")
            finally:
                os.dup2(saved, 1)
                os.close(saved)
            out.seek(0)
            return status, out.read()

    @unittest.skipUnless(shutil.which("node"), "needs node")
    def test_status_and_logout_through_the_gateways_tool(self):
        access = self.access({
            "https://api.openai.com/auth": {"chatgpt_account_id": "acct-1", "chatgpt_plan_type": "pro"},
            "https://api.openai.com/profile": {"email": "team@example.com"},
        })
        credential = {"type": "oauth", "access": access, "refresh": "r", "expires": 1796281152416, "accountId": "acct-1"}
        with tempfile.TemporaryDirectory() as d:
            sign_in = codexauth.CodexSignIn(self.SCRIPT, Path(d) / "codex.json", "mu-dsh")
            self.assertFalse(sign_in.signed_in())
            self.assertEqual(self.run_captured(sign_in, "status"), (1, "not signed in to ChatGPT: run `mu-dsh codex login`\n"))
            sign_in.credentials.write_text(json.dumps(credential))
            self.assertTrue(sign_in.signed_in())
            status, out = self.run_captured(sign_in, "status")
            self.assertEqual(status, 0)
            self.assertIn("account:  team@example.com (pro), id acct-1", out)
            status, out = self.run_captured(sign_in, "logout")
            self.assertEqual((status, out.splitlines()[0]), (0, "removed the ChatGPT sign-in; Codex requests fail until the next `mu-dsh codex login`"))
            self.assertFalse(sign_in.signed_in())
            self.assertEqual(self.run_captured(sign_in, "logout"), (0, "mu-dsh was not signed in to ChatGPT\n"))

    def test_runs_unprivileged_as_the_caller(self):
        sign_in = codexauth.CodexSignIn(Path("/x/codexcli.ts"), Path("/y/codex.json"), "mu-dsh")
        if os.geteuid() == 0:
            self.skipTest("as root it switches to the gateway's user")
        self.assertEqual(sign_in._credentials(), {})
        with self.assertRaisesRegex(codexauth.CodexAuthError, "cannot run /x/codexcli.ts"):
            sign_in.run("status", "/nonexistent/node")


if __name__ == "__main__":
    unittest.main()
