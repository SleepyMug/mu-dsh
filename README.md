# mu-dsh

Multi-user [DeepSeek Harness](https://www.npmjs.com/package/@deepseek-ai/dsh) (dsh) for one Linux host.
A root service installs a pinned dsh, creates a Unix account per user (or
serves an existing one), runs one `dsh web` per user (as that user, in a
`~/.dsh` mu-dsh owns), and puts a login gateway in front of them. Users sign
in with a password of mu-dsh's own; accounts it creates have none.
Every user's dsh is pre-configured to reach one shared OpenAI-compatible
inference service through a relay that holds the real API key, and optionally
OpenAI's Codex models and image generation through one ChatGPT sign-in the
relay holds for everyone.

Intended for a trusted on-premises network: the gateway accepts passwords
over plain HTTP, and other shell users on the host are not treated as adversaries.

```
 browser ──► gateway :8080 ── /login, /logout
                 │
                 └─ /u/<user>/* ──► 127.0.0.1:<port>  dsh web (runs as <user>)
                                         │
 relay 127.0.0.1:8401 ◄──────────────────┘  per-user key
   ├─ /v1/*                ──► upstream LLM (real key)
   ├─ /codex/v1/responses  ──► Codex backend (shared ChatGPT sign-in; optional)
   ├─ /codex/v1/images/generations ──► Codex backend's image tool (same sign-in)
   └─ /deepseek/v1/tools/{search,fetch} ──► DeepSeek Search API (site key; optional)
```

## Usage

mu-dsh keeps to `/opt/mu-dsh` (the code `install.sh` copies),
`/etc/opt/mu-dsh` (the configuration) and `/var/opt/mu-dsh` (everything
written afterwards). Its command, `mu-dsh`, is a link in `/usr/local/sbin`.
Where sudo's `secure_path` leaves that out (RHEL and Fedora), use
`sudo /opt/mu-dsh/bin/mu-dsh`.

**Setup**
1. Prerequisites: systemd, `python3` 3.11+ on `PATH`, Node.js 23.6+ with npm (anywhere).
2. `git clone --recurse-submodules git@github.com:SleepyMug/mu-dsh.git && cd mu-dsh && sudo ./install.sh`
3. `sudoedit /etc/opt/mu-dsh/config.toml`: `[runtime]` (`node` and `npm` by absolute path), an
   inference service (`[llm]`, `[codex]` with a `default_model`, or both); optionally `public_url` (left out, users open `http://<any of this host's IPv4 addresses or names>:8080/`; behind a reverse proxy, see [Behind a reverse proxy](#behind-a-reverse-proxy)).
4. `sudo systemctl enable --now mu-dsh` (first start downloads dsh from npm).

**Users** (each has a Unix account, which mu-dsh creates or which already exists, and a web password)
- Create (a new account, without a password): `sudo mu-dsh user create alice`
- Add (an existing account without `~/.dsh`): `sudo mu-dsh user add carol`
- Set their web password (admin, no rules applied): `sudo mu-dsh user passwd alice`
- Disable / enable (stops dsh and web sign-in): `sudo mu-dsh user disable|enable alice`
- New relay key: `sudo mu-dsh user rotate-key alice`
- Restart their dsh: `sudo mu-dsh user restart alice` (`--recovery`: without their own settings)
- Set their dsh settings aside: `sudo mu-dsh user reset-settings alice`
- Delete a created user (deletes account and home): `sudo mu-dsh user delete alice`
- Remove an added user (deletes `~/.dsh`; the account stays): `sudo mu-dsh user remove carol`
- List: `sudo mu-dsh user list`

**dsh update**
1. Change `[dsh] version` in `config.toml`.
2. `sudo systemctl restart mu-dsh`

**Model configuration**
1. Edit `[llm]` (`base_url`, `api_key`, `default_model`) and `[[llm.models]]`, and/or `[codex]`, in `config.toml`.
   At least one of the two is required; with `[codex]` alone, `codex.default_model` is everyone's default.
2. `sudo systemctl reload mu-dsh`

**Shared ChatGPT (Codex) models and image generation** (optional; see "Shared ChatGPT sign-in")
1. For the Codex models: add a `[codex]` table to `config.toml` (an empty one will do) and `sudo systemctl reload mu-dsh`.
2. `sudo mu-dsh codex login`: open the page it names, sign in to the ChatGPT account, enter the code.
   Image generation needs only this step: every user's dsh then lists the `generate-image` skill.
- Check: `sudo mu-dsh codex status`; forget it: `sudo mu-dsh codex logout` (image generation goes with it).

**Proxy and other environment variables for users' dsh**
1. Set them under `[dsh.env]` in `config.toml` (e.g. `HTTPS_PROXY`, `NO_PROXY`, `NODE_EXTRA_CA_CERTS`).
2. `sudo systemctl reload mu-dsh`
- npm (dsh install): `sudo systemctl edit mu-dsh`, add `[Service]` / `Environment=HTTPS_PROXY=http://proxy:3128`.

**Node.js update**
1. Point `[runtime] node` and `npm` at the new install.
2. `sudo systemctl restart mu-dsh` (the gateway follows on its own).

**mu-dsh update**
- `git pull && git submodule update --init --recursive && sudo ./install.sh && sudo systemctl restart mu-dsh`

**Uninstall**
- Keep users and data: `sudo ./install.sh --uninstall`
- Remove everything, including created accounts (added ones lose only `~/.dsh`): `sudo ./install.sh --uninstall --purge`

**Logs**
- `journalctl -u mu-dsh -u mu-dsh-gateway`

**What users do**
1. Open the public URL; sign in with their user name and web password.
2. They land in their own dsh. `/` has "Change password", the workspace actions below, and "Sign out".
3. A password they set must have at least 8 characters and must not be their user name. It is only for signing in here.
4. Workspace actions on `/` (and on the "Starting" page when dsh will not start):
   - **Restart workspace** — e.g. after editing `~/.dsh/.env`.
   - **Start in recovery mode** — dsh without their own settings, plugins and `~/.env`, to fix them; **Leave recovery mode** returns.
   - **Reset my settings…** — sets `~/.dsh/profiles/web/cordis.patch.yml` aside as `.bak-<time>` and restarts.
5. In dsh, the Files tab in the right sidebar follows the disk as it changes, and a link to a folder (in a
   reply, or anywhere dsh opens files) opens that folder the same way; files and folders have download
   buttons (folders as ZIP). See "Files tab and downloads".

## Components

| Part | Language | Runs as | Role |
|---|---|---|---|
| `control/` → `mu-dsh` | Python 3.11+, stdlib only | root | CLI, Unix accounts, provisioning, dsh install, supervising one dsh per user, password checks |
| `gateway/` | TypeScript on Node ≥ 23.6, no runtime dependencies | `mu-dsh` | login, per-user reverse proxy (HTTP + WebSocket), LLM relay |
| `plugins/` | dsh plugins, one git submodule each (built output committed in each) | in each user's dsh and browser | `mu-dsh-files`: a Files tab with folder links and downloads in dsh's web UI |

They share two things in `/run/mu-dsh`: `gateway.json` (users and process state,
format in `control/state.py`), written by the Python side and watched by the
gateway; and `control.sock` (`control/controlserver.py`), where the gateway asks
the root daemon to check or change a web password and to carry out a
signed-in user's workspace actions. The `mu-dsh user restart` and
`reset-settings` commands use the same socket.

Both halves use plain constructor injection: every class receives its
collaborators, and one composition root per half builds them all, so
reading it shows how the system fits together.

* `control/wiring.py` — `UserStore` + `Accounts` → `UserAdmin` (user lifecycle);
  `Provisioner` → `Launcher` → `Supervisor`; `DshInstaller` → `SpecBuilder`;
  `UserStore` + `WorkspaceRequests` → `ControlServer`; all of
  them plus `SiteLayers`, `CodexCatalog`, `ConfigFile`, `StateFile`, `SessionSecret`,
  and `PidFile` → `Daemon`, which carries out queued workspace requests on its main loop.
  `cli.py` only parses arguments and calls these services.
* `gateway/src/app.ts` — a `StateSource` (`StateFile` in production,
  `MemoryState` in tests), `Sessions`, a `Control` (`SocketControl`), `DshProxy`,
  and a `Logger` → `Gateway`; `StateSource` + `CodexAuth` + `Logger` → `Relay`.
  `main.ts` only loads the state file and listens.

### Users and passwords

Each user has a Unix account, which keeps their dsh and its tools apart from
everyone else's. It comes one of two ways, and leaves the same way:

| | Account | Comes with | Leaves with |
|---|---|---|---|
| Created | new: home directory, `/bin/bash`, no password (`useradd` leaves it locked) | `mu-dsh user create`, which refuses names that already exist | `mu-dsh user delete`: stops all its processes, deletes the account and home |
| Added | already there; nothing about it changes | `mu-dsh user add` | `mu-dsh user remove`: stops its dsh, deletes `~/.dsh`; the account, the rest of the home, and its other processes stay |

`delete` refuses an added user and `remove` a created one, so an existing
account is never deleted by mistake; `--uninstall --purge` follows the same
rule. `user add` refuses:

* system accounts (outside `UID_MIN`..`UID_MAX` of `/etc/login.defs`), which
  includes root and mu-dsh's own service account;
* accounts that already have `~/.dsh`: mu-dsh owns that directory for as long
  as it serves the account, and deletes it on `remove`;
* members of root-equivalent groups (`sudo`, `wheel`, `admin`, `docker`,
  `lxd`, `incus-admin`, `libvirt`, `disk`, `root`), unless given
  `--allow-privileged`: their dsh, an agent with a shell, would be that
  powerful from the web.

mu-dsh never logs anyone in to these accounts: an administrator may give a
user SSH keys or a shell password (an added account keeps whatever it had),
which mu-dsh ignores. Signing in to the web takes a password of
mu-dsh's own, kept as a salted scrypt hash in `/var/opt/mu-dsh/state/users.json`,
which only root reads (`control/passwords.py`). The root daemon checks it when
the gateway asks, and every refusal waits 2 seconds. Only managed, enabled
users can sign in.

Signed-in users get a small portal at `/` (open the workspace, change password,
sign out). The password page at `/account/password` checks the current
password; a new one must have at least 8 characters and must not be the user
name. (`mu-dsh user create`/`add`/`passwd` are admin actions and set any password.)

### How each user's dsh is configured

dsh loads a user's profile normally; mu-dsh adds a layer of defaults the user
can override and a thin layer of policy they cannot. dsh composes, lowest first:

| Layer | Written by | Contents |
|---|---|---|
| dsh's own bundles (`dsh-base`, `dsh-web-app`, …) | dsh | shipped defaults |
| `mu-dsh-defaults` bundle (`/var/opt/mu-dsh/dsh/node_modules/`) | mu-dsh, shared, root-owned | the relay as the model provider (and as the Codex provider, with `[codex]`), the default model, mu-dsh's plugins, the site skills, and `generate-image` while signed in to ChatGPT |
| `~/.dsh/profiles/<profile>/cordis.patch.yml` | the user, dsh's settings UI | anything, including other models or providers |
| `~/.dsh/cordis.patch.yml` (home-level) | mu-dsh, rewritten each start | policy: telemetry off; DeepSeek's model-turn web search off, and its Search API too unless `[deepseek]` is set |

mu-dsh lists its bundle in every profile built on `dsh-base` (creating `web`
and `headless` up front), right after dsh's own bundles, so the shell `dsh`
(`/var/opt/mu-dsh/dsh/bin/dsh`, which runs the current version on the
configured node) gets the same setup. dsh's settings refuse edits that
the home-level patch would override.

`~/.dsh/.env` starts with a marked block holding `MUDSH_LLM_KEY` (the user's
relay key) and the `[dsh.env]` variables dsh accepts there; lines the user
adds below it win. Variables dsh only takes from its launch environment
(`NODE_EXTRA_CA_CERTS`, `NODE_OPTIONS`, `DSH_*`, …) are set there instead, and
apply only to the dsh mu-dsh runs.

If a user's own configuration stops their dsh from starting, the gateway's
"Starting" page shows dsh's error, and the supervisor keeps retrying until the
file is fixed. From there (or from `/`) the user can:

* **Start in recovery mode.** mu-dsh rebuilds the profile `mu-dsh-recovery`
  from dsh's shipped web template (`dsh --from-default-profile web`) plus the
  defaults bundle, and runs that instead of `web`, started in `~/.dsh` so that
  `~/.env` is not read. The user's settings and plugins do not load; sessions,
  stored keys, the policy and `~/.dsh/.env` do, except that lines naming
  variables dsh refuses there (`PATH`, `DSH_*`, …) are commented out with a
  note. Settings changed while in recovery mode go to the throwaway profile.
  Recovery mode lasts until the user leaves it or the service restarts.
* **Reset my settings.** The user's `profiles/web/cordis.patch.yml` is renamed
  to `cordis.patch.yml.bak-<ms>` and replaced by an empty one; installed plugins
  stay installed.
* **Restart workspace**, which also skips the retry backoff.

### Plugins

Each directory under `plugins/` is a dsh plugin in its own repository,
included as a git submodule; each commits its built output in `lib/`, so
nothing is built on the server. `install.sh` copies every plugin's
`package.json` and `lib/` to `/opt/mu-dsh/plugins/<dir>/` (and refuses to
run while a submodule is not checked out). The daemon installs each next to
dsh under its package name, lists it as a dependency of the defaults bundle
(dsh resolves the packages a bundle's rows name through the bundle's own
dependencies), and mounts it with one row in the bundle's patch. A plugin
whose submodule is removed is uninstalled the next time mu-dsh starts or
reloads.

A user can turn a plugin off for themselves with a row in their profile
patch, e.g. `- id: mu-dsh-files` / `disabled: true`.

To change a plugin, work in its repository (`plugins/<dir>` is a checkout of
it): build, test, commit `lib/` with the sources, and push. Then commit the
new submodule commit in mu-dsh (`git add plugins/<dir>`). To add one:
`git submodule add https://github.com/<owner>/<repo>.git plugins/<name>`.
Submodule URLs are absolute HTTPS URLs, so a server fetches plugins without
keys and nothing depends on where other repositories are cloned. To push from
a submodule checkout over SSH:
`git config --global url."git@github.com:".pushInsteadOf "https://github.com/"`.

The plugins use dsh's internal web client APIs, so a dsh upgrade can break
them. mu-dsh-files is built so that this costs only its own features: if any
part of it fails, dsh starts without it and the browser console says why.

### Site skills

A directory of knowledge (documents, scripts, data) can be offered to every
user's agents as a skill, without committing it anywhere:

```sh
sudo mu-dsh skill add company-kb /path/to/knowledge \
     --description "Company deployment runbooks and helper scripts. Use for deployment questions."
sudo mu-dsh skill list
sudo mu-dsh skill remove company-kb
```

* `skill add` copies the directory to `/var/opt/mu-dsh/skills/company-kb/`,
  root-owned and readable by everyone (scripts stay executable; `.git` is left
  out). Running it again replaces the skill.
* Symbolic links are kept if they point within the skill directory (they are
  rewritten as relative links, so they point into the copy), or if they are
  absolute and point to something only root can change: the target and every
  directory on its real path owned by root and writable by no one else, and,
  for a directory, everything in it too. Others are refused: dsh follows links
  in site skills, so they would let another account change what every user's
  agents read and run. `skill list` checks the links again and marks a skill
  invalid when one no longer qualifies (e.g. its target changed owner).
* A skill is dsh's usual format: a `SKILL.md` (frontmatter `name` and
  `description`, then instructions) and the files it refers to. A directory
  without one gets a `SKILL.md` from `--description`, saying what the skill is
  for and listing what is in it; a directory with its own is checked and kept
  (its `name` must be the one it is added as). The description is what the
  model sees when deciding whether to load the skill: say what it is and when
  to use it.
* The defaults bundle mounts a second instance of dsh's own filesystem skill
  provider on `/var/opt/mu-dsh/skills` (row `mu-dsh-skills`). dsh lists the
  site skills next to each user's own; a user's or project's skill of the
  same name wins. When the model loads one, dsh gives it the skill's
  directory, so it reads the files and runs the scripts there, as the user.
* Changes take effect in new sessions without a restart (dsh watches the
  directory).

Everything in a site skill is readable by every account on the host, not
only mu-dsh's users: keep secrets out of it. Agents cannot change it; a script
that writes output must write it elsewhere (the working directory, `/tmp`).
A user can turn the site skills off for themselves with `- id: mu-dsh-skills`
/ `disabled: true` in their profile patch.

### Files tab and downloads

[mu-dsh-files](https://github.com/SleepyMug/mu-dsh-files) (`plugins/mu-dsh-files`)
changes nothing in dsh itself; it uses the extension points dsh's web client
has. Its README describes how it works.

* **Files tab.** It takes over dsh's Files tab, so dsh's guide card and
  Workspace files shortcut open it as before. It is a tree of the session's
  working directory: expand folders inline, open files, go up a level,
  reload. While it is visible it follows the disk: every folder shown open
  is watched, and is listed again shortly after it changes. If the watches
  stop (the connection dropped, say), a dot on the reload button says
  changes may be missing until they are back.
* **Folder links.** A link to a folder opens a Files tab rooted there; a
  link to the working directory opens the Files page. Links to files open
  dsh's preview as before, keeping the line a link points at; this costs
  one small request before every file opens.
* **Downloads.** There is a download button:
  * in dsh's file preview header and its "cannot preview" state;
  * on every row and on the header of a Files tab.

  Folders download as a ZIP archive named after them. The button asks
  first, so a refusal is shown next to it, naming the path: dsh may not
  read the file, or the folder is over 65,535 entries or 2 GiB.

Its host half adds three routes to dsh's `/api` (`mu-dsh-files.entry`,
`.download`, and `.watch`). dsh authenticates them like its own, and they
go through dsh's filesystem service, so they reach exactly what the user's
dsh may read, as the user. If it fails to load, dsh's own preview, links and
Files tab work as without it.

### Shared ChatGPT sign-in (Codex models)

With a `[codex]` table, every user's dsh also lists OpenAI's Codex models,
served through one ChatGPT account (a Plus, Pro or Business subscription) that
the relay holds; users need no OpenAI account of their own.

* **What users' dsh sees.** Another provider, `mu-dsh-codex` ("ChatGPT
  (Codex)"), of the ordinary `openai-responses` kind, at the relay's
  `/codex/v1`, with their usual relay key. Its models are the Codex chat models
  of the installed dsh's own catalog (pi-ai's, the one dsh's `openai-codex`
  route uses), read when mu-dsh starts or reloads (`control/codexcatalog.py`),
  or the ones `[[codex.models]]` lists. Each model is listed with the thinking
  levels it takes and what each sends, so the Effort menu offers that model's
  levels and the backend gets the effort dsh's own Codex route would send
  (`minimal` goes out as `low`, `off` as `none` or not at all). `[codex]
  default_model` makes one of them everyone's default.
* **What the relay does** (`gateway/src/codex.ts`). It sends each request to
  the Codex backend as the shared account: its access token and account id,
  Codex's beta header and originator, `store: false` and encrypted reasoning
  (so later turns can replay it), and turns Codex's own stream events into
  ones a Responses client understands. It refreshes the sign-in shortly before
  it expires (once, however many requests are waiting) and writes the new one
  back: OpenAI replaces the refresh token on every refresh, so the relay is
  the only one that may refresh it. A request the backend refuses as
  unauthorized is retried once with a fresh sign-in.
* **Signing in.** `mu-dsh codex login` runs a device-code sign-in: it prints
  a page and a code, you sign in to ChatGPT in any browser and enter the code,
  and the credential is saved to `/var/opt/mu-dsh/gateway/codex.json`. The
  relay uses it from the next request. Without a sign-in, or once it has been
  revoked, Codex requests fail with a message telling users to ask an
  administrator to run `mu-dsh codex login`.
* **Who touches the credential.** Only the gateway's user, `mu-dsh`. The
  `mu-dsh codex` commands need root only to switch to it: they run the
  gateway's own tool (`gateway/src/codexcli.ts`) as `mu-dsh`, which signs in,
  shows the status, and saves or removes the file. Root never opens anything
  in the gateway's state directory, so a compromised gateway cannot turn an
  admin command into a root write elsewhere, and nothing that talks to OpenAI
  runs as root. `/etc/opt/mu-dsh/config.toml` and `/var/opt/mu-dsh/state` stay root's: the daemon
  acts on them as root (they name the Node binary it runs, what npm installs,
  and which accounts it starts processes as), so the gateway's user must not
  be able to change them.

`[codex]` can be the only inference service: leave `[llm]` out and set
`[codex] default_model`. Users then have nothing to fall back on while the
sign-in is missing, revoked, or over its usage limit, and the relay refuses
`/v1`.

Users share the account's usage limits, and OpenAI sees one account. Whether
that use of the subscription is allowed is between you and OpenAI.

### Image generation

Whenever mu-dsh is signed in to ChatGPT, with or without `[codex]`, users'
agents can make and edit images on the subscription, the way Codex itself
does; there is nothing to configure.

* **The relay** (`gateway/src/images.ts`) serves
  `POST /codex/v1/images/generations` in the OpenAI Images API's shape
  (`prompt`, `size`, `quality`, `background`, `output_format`; one image,
  returned as `b64_json`), plus `images`, a list of `data:` URLs to edit or
  match. The backend takes `size` and `quality` but goes by the prompt: a
  prompt for a wide banner comes back wide whatever `size` says. The ChatGPT backend has no Images API, but its Responses API runs the
  built-in `image_generation` tool (gpt-image), so the relay sends a Responses
  request that makes a Codex chat model call that tool once, and returns the
  image the stream carries. The model is the cheapest of the installed dsh's
  Codex catalog by price (of `[codex]`'s models, with `[[codex.models]]`),
  since all it does is call the tool. Callers use their relay key, as for
  everything else, and the journal logs each request by user.
* **The skill** (`skills/generate-image`, copied to `/opt/mu-dsh/skills`): a
  `SKILL.md` saying when and how to use it, and a dependency-free script,
  `generate-image.mjs PROMPT -o FILE [--size] [--quality] [--transparent]
  [--image FILE]...`, which reads the user's relay key and the relay's address
  (`MUDSH_LLM_KEY`, `MUDSH_RELAY_URL`) from the mu-dsh block of
  `~/.dsh/.env`. While there is a sign-in, the daemon copies it into the
  defaults bundle (`mu-dsh-defaults/skills/`) and lists it through a skill
  provider of its own; the daemon notices `mu-dsh codex login` and `logout`
  within a second and reloads, which restarts every user's dsh once. A user's
  own skill named `generate-image` takes its place.
* **Limits.** Every image counts against the one account's limits, shared by
  all users and with the Codex models' chat; there are no per-user quotas.
  Turning it off means signing out.

### Web search through DeepSeek

With a `[deepseek]` table, dsh's `web_search` tool works for every user through
DeepSeek's Search API. The defaults bundle points dsh's `web-deepseek-api`
provider at the relay's `/deepseek/v1/tools` with the user's relay key, and
selects it for search; the relay swaps in the site's key. It passes only
`POST /deepseek/v1/tools/search` and `/fetch`, so users cannot spend the key on
DeepSeek's chat models. Pages are still fetched from this host (dsh's own HTTP
fetch), so `web_fetch` reaches internal URLs as before. dsh's other DeepSeek
search, which runs a whole DeepSeek model turn per search, stays off.

Queries go to DeepSeek; with `send_original_question = true`, so does the
first 128 characters of the prompt that led to each search (off by default).
One key pays for everyone's searches; the relay logs who searched.

### How sign-in works

0. dsh only accepts requests whose `Host` is one it trusts (and WebSockets
   whose `Origin` matches it). With `public_url` set, those are its host names;
   without it, each dsh trusts the machine's own global IPv4 addresses,
   hostname, and FQDN (found at start or reload). Loopback names always work.
1. `POST /login` asks the daemon to check the web password and sets the
   gateway's `mu_dsh_session` cookie.
2. `/u/<user>/*` is proxied only for that user. The original `Host` header is
   kept (dsh checks it against `--trusted-host`), and the gateway's cookie is
   removed before the request reaches dsh.
3. dsh answers its index with 401 until the browser holds dsh's own cookie. The
   gateway turns that 401 into a redirect through dsh's launch-token exchange
   (`?token=`); the supervisor reads the token from dsh's startup output.
4. dsh's cookie has `Path=/` and a name derived only from the host, so the
   gateway rewrites its path to `/u/<user>/` to keep users' cookies apart.

### Behind a reverse proxy

A TLS-terminating proxy (nginx, Caddy, ...) may serve the gateway at the root
of a host name or under a path. Set `public_url` to what users type, bind the
gateway to loopback, and name the proxy in `trusted_proxies`:

```toml
[gateway]
listen = "127.0.0.1:8080"
public_url = "https://example.com/dsh"   # or "https://dsh.example.com"
trusted_proxies = ["127.0.0.1"]
```

* **Path.** With a path in `public_url`, everything is under it:
  `/dsh/login`, `/dsh/u/<user>/`, and the sign-in cookie's `Path=/dsh/`. The
  proxy forwards the path unchanged (it does not strip `/dsh`); the gateway
  answers anything outside it with 404. Each dsh is told its full public URL
  (`https://example.com/dsh/u/<user>/`).
* **Host.** The proxy must keep the browser's `Host` header as sent,
  port included: the gateway passes it to dsh, which refuses hosts it does not
  trust (`public_url`'s) and WebSockets whose `Origin` does not match it.
  Caddy keeps it; nginx needs `proxy_set_header Host $http_host`. (`$host`
  drops the port, so on a port other than 80/443 pages load but dsh refuses
  the WebSocket with 403. `$http_host` is right over HTTP/2 too.)
* **WebSockets and streams.** dsh's UI runs over a WebSocket, and model
  replies and the Files tab's watch stream are long-lived responses: the proxy
  must pass upgrades, not buffer, and allow hour-long reads.
* **Client address.** From an address in `trusted_proxies`, the gateway takes
  the user's address from `X-Forwarded-For`: walking back from the nearest
  entry, the first that is not a trusted proxy (what the browser wrote itself
  is never believed). It is in the gateway's sign-in log lines and is what dsh
  receives as `X-Forwarded-For`. From anyone else the header is ignored.
* **HTTPS.** An `https://` `public_url` makes the sign-in cookie `Secure` and
  tells dsh the connection is HTTPS (`X-Forwarded-Proto`).
* **Several names.** `public_url` may be a list, when users reach the gateway
  by more than one name, e.g. through a proxy and through an ssh tunnel:
  `public_url = ["https://example.com/dsh", "http://gw.internal:8080/dsh"]`.
  Every one's host is trusted by dsh; all must have the same path (the
  gateway serves under one); the first is the address dsh advertises. Each
  request is HTTPS or not by the URL whose host and port the browser used
  (the first for any other), so the cookie is `Secure` only where the browser
  is on `https://`. A sign-in belongs to the name it was made on.

The system tests run both of these (at `/` and at `/dsh`, on a port other
than 80/443) in front of the gateway.

nginx:

```nginx
map $http_upgrade $connection_upgrade { default upgrade; '' close; }

server {
    listen 443 ssl;
    server_name example.com;
    # ssl_certificate ...; ssl_certificate_key ...;

    location /dsh {                          # or "location /" for a host of its own; no trailing
                                             # slash, or nginx answers /dsh itself, with its own port
        proxy_pass http://127.0.0.1:8080;    # no URI part: the path passes unchanged
        proxy_http_version 1.1;
        proxy_set_header Host $http_host;      # with the port, if users type one
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection $connection_upgrade;
        proxy_buffering off;
        proxy_read_timeout 1h;
        proxy_send_timeout 1h;
        client_max_body_size 100m;
    }
}
```

Caddy (keeps `Host` and sets `X-Forwarded-For` itself):

```
example.com {
    handle /dsh* {                           # or no handle block for a host of its own; not handle_path, which strips the path
        reverse_proxy 127.0.0.1:8080 {
            flush_interval -1
        }
    }
}
```

## Install

Prerequisites: systemd, `python3` ≥ 3.11 on `PATH`, and Node.js ≥ 23.6 with
its npm anywhere on the machine (Debian 13's packaged Node is too old; the
nodejs.org tarball unpacked in, say, `/opt/node` will do), named by absolute
path in the configuration. mu-dsh never looks for node or npm on `PATH`: it
runs the gateway, every user's dsh, and npm (as a script of that node) with
the configured ones. It needs network access to the npm registry (or a
mirror) on first start.

```sh
git clone --recurse-submodules <repo> mu-dsh && cd mu-dsh
sudo ./install.sh                     # code → /opt/mu-dsh, /etc/opt/mu-dsh, /var/opt/mu-dsh, the units, the command
sudoedit /etc/opt/mu-dsh/config.toml  # [runtime] node and npm, public URL, inference service, models
sudo systemctl enable --now mu-dsh    # first start installs dsh from npm
sudo mu-dsh user create alice         # a new user; prompts for their web password
```

Users then open `public_url` (e.g. `http://gw.example.internal:8080/`) and sign in.

Upgrade mu-dsh: `git pull && git submodule update --init --recursive && sudo ./install.sh && sudo systemctl restart mu-dsh`.
Upgrade dsh: change `dsh.version` in the config, then `sudo systemctl restart mu-dsh`.
Remove: `sudo ./install.sh --uninstall` removes `/opt/mu-dsh`, the command and the
units and keeps users, `/etc/opt/mu-dsh` and `/var/opt/mu-dsh`; `--uninstall --purge`
also deletes `/etc/opt/mu-dsh`, `/var/opt/mu-dsh`, the accounts mu-dsh created, with their homes, and the
`~/.dsh` of accounts it added.

| Path | Contents |
|---|---|
| `/opt/mu-dsh/bin/mu-dsh` | the command (a launcher for `python3` from `PATH`); `/usr/local/sbin/mu-dsh` links to it |
| `/opt/mu-dsh/{control,gateway,plugins,skills}` | code; `plugins/<dir>` holds each plugin's `package.json` and `lib/`; `skills/` the skills mu-dsh ships |
| `/etc/opt/mu-dsh/config.toml` | configuration (0600; holds the upstream key) |
| `/var/opt/mu-dsh/state/` | 0700: `users.json` (managed users, ports, relay keys, web password hashes), `session-secret` |
| `/var/opt/mu-dsh/dsh/versions/<v>`, `current` | pinned dsh installs (current + previous kept) |
| `/var/opt/mu-dsh/dsh/bin/dsh` | runs the current dsh on the configured node, for shells |
| `/var/opt/mu-dsh/dsh/node_modules/mu-dsh-defaults` | generated defaults bundle (provider, default model; `skills/` the shipped skills that apply) |
| `/var/opt/mu-dsh/dsh/node_modules/<plugin>` | each plugin, by package name, copied from `/opt/mu-dsh/plugins` |
| `/var/opt/mu-dsh/cache/npm/` | npm's cache for dsh installs |
| `/var/opt/mu-dsh/gateway/codex.json` | the shared ChatGPT sign-in (0600, owned by `mu-dsh`; the relay refreshes it) |
| `/var/opt/mu-dsh/skills/<name>/` | site skills (`mu-dsh skill add`), readable by everyone; `skills.staging/` is where they are built |
| `/run/mu-dsh/gateway.json`, `control.sock` | control plane ↔ gateway (root:mu-dsh); systemd removes it on stop |
| `/etc/systemd/system/mu-dsh{,-gateway}.service` | the units |

## Configuration

See `packaging/config.example.toml`; every key is documented there. After
editing, `sudo systemctl reload mu-dsh` re-provisions every user and restarts
only the dsh instances whose configuration changed.

## Commands

```
mu-dsh user create NAME [--password-stdin]  # a new Unix account (no password) and a web password
mu-dsh user add NAME [--password-stdin] [--allow-privileged]  # serve an existing account without ~/.dsh
mu-dsh user delete NAME                     # a created user: deletes the account and its home
mu-dsh user remove NAME                     # an added user: deletes ~/.dsh; the account stays
mu-dsh user passwd NAME [--password-stdin]  # sets the web password; no reload needed
mu-dsh user enable|disable NAME
mu-dsh user rotate-key NAME             # new relay key; restarts that user's dsh
mu-dsh user restart NAME [--recovery]   # restart now; --recovery skips the user's own settings
mu-dsh user reset-settings NAME         # back up and clear their dsh settings, then restart
mu-dsh user list [--names] [--created | --added]
mu-dsh skill add NAME DIR [--description TEXT]  # copy DIR in as a site skill (again: replace it)
mu-dsh skill list
mu-dsh skill remove NAME
mu-dsh codex login                      # sign in to the ChatGPT account [codex] and image generation share (runs as mu-dsh)
mu-dsh codex status                     # whose sign-in it is, and until when its token is good
mu-dsh codex logout
mu-dsh check-config
mu-dsh install-dsh                      # systemd runs this before every start
mu-dsh serve                            # the service itself
mu-dsh gateway                          # the gateway (its unit runs this as mu-dsh, on the configured node)
```

User changes signal the running service to reload; nothing else needs restarting.
Logs: `journalctl -u mu-dsh -u mu-dsh-gateway` (each dsh's output is
prefixed with its user; relay requests are logged per user).

## Tests

```sh
python3 -m unittest discover -s tests/unit      # control plane (host)
cd gateway && node --test test/                 # gateway (host)
cd plugins/mu-dsh-files && pnpm install && pnpm test   # a plugin's own tests (see its README)
python3 tests/vm/vm.py test                     # full system tests in a QEMU VM
```

The system tests need `qemu-system-x86_64`, `qemu-img`, `ssh`, and ideally
`/dev/kvm`. The first run downloads the Debian 13 cloud image and Node.js
(checksums verified) and builds `tests/vm/.cache/base.qcow2`: packages, Node,
a pre-existing account `carol` (which `user create` must refuse and `user add` serves), and a warm npm cache. That takes a couple of
minutes and is redone automatically when `guest-prep.sh`, the Node version, or
the pinned dsh version changes. Every run then boots the base image with QEMU
`-snapshot`, so each run starts from the same clean state and nothing is written
back. The suite installs mu-dsh with `install.sh`, starts a fake OpenAI-compatible
upstream in the VM (`tests/vm/fake_llm.py`), and checks provisioning, sign-in,
isolation, WebSockets, the relay, a real `dsh headless` model call, the
plugin's routes and browser code through the gateway, crash
recovery, user settings overriding defaults but not policy, a broken user
configuration shown on the Starting page, web password changes (apart from Unix passwords), adding and removing an
existing account, reloads, a reboot, account deletion, and uninstall.

```sh
python3 tests/vm/vm.py test -k relay --keep     # run up to test_10_relay; keep the VM afterwards
python3 tests/vm/vm.py up                       # a fresh VM to poke at
python3 tests/vm/vm.py ssh                      # shell into it
python3 tests/vm/vm.py down
python3 tests/vm/vm.py build-base --force       # rebuild the base image
```

For type-checking the gateway: `cd gateway && npm install && npm run typecheck`.
A plugin type-checks in its own repository; mu-dsh-files's dev dependencies pin
dsh's packages at the version in `packaging/config.example.toml`.

## Known limitations

* Sign-in sends passwords over plain HTTP; put a TLS-terminating proxy in
  front for anything beyond a trusted LAN. Repeated failures are slowed only by
  the 2-second wait on each refusal; there is no lockout.
* Disabling a user stops their dsh and web sign-in, not other ways into their
  Unix account (SSH keys; an added account's own password).
* An added account's own `dsh` installation, if it has one, uses the same
  `~/.dsh` as mu-dsh's pinned version, and does not find mu-dsh's defaults
  bundle (dsh skips it with a warning).
* Changing a password does not end existing gateway sessions; disabling or
  removing a user does.
* Without `[deepseek]`, dsh's `web_search` tool may still be listed in agent
  presets; it has no backend, so calls to it fail.
* dsh patches replace a row's whole config. Once a user edits the model
  provider (e.g. in the Models page), their profile holds a full copy of it and
  later `[[llm.models]]` changes no longer reach them until they reset it.
* The relay and `mu-dsh codex login` reach `chatgpt.com` and `auth.openai.com`
  directly; neither uses `[dsh.env]`'s proxy, so the host needs outbound HTTPS
  to both.
* Codex models are served as a plain Responses route, so features only dsh's
  own `openai-codex` route has are missing: changing effort mid-conversation
  without losing the prompt cache, and Codex's grammar and tool-search tools.
  Effort itself is exact.
* A profile the user creates later gets the defaults bundle the next time
  their dsh is started by mu-dsh.
* All enabled users' dsh instances start at boot (one Node process each).
* mu-dsh-files is built and tested against the pinned dsh version. After
  changing `[dsh] version`, check the Files tab. If dsh's client API moved,
  the plugin's features are missing until it is updated. dsh itself is
  unaffected, and its own Files tab comes back.
* A proxy in front of the gateway must pass the watch stream through without
  buffering it. The host asks nginx not to buffer it, with
  `X-Accel-Buffering: no`; other proxies may need their own setting.
  Otherwise the Files tab only changes when reloaded.
