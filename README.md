# devdash

A phone-sized dashboard for the devcontainers on this machine: which projects
exist, whether their container is running, which VS Code windows are open, and
what CI last said about them — plus the two things you actually want from a
phone, **Start & Open** and **Stop**.

It is a stdlib-only Python server (`ThreadingHTTPServer`) serving a static
SvelteKit build, installed as a launchd LaunchAgent and bound to the tailnet.
It reuses [devopen](https://github.com/nickbrett1/devopen) to open a project and
[devreap](https://github.com/nickbrett1/devreap) for the container and
VS Code-window facts, so it duplicates neither one's config.

## Capabilities

This project includes the following capabilities:

- **Doppler Secrets Management**: Integrates Doppler for secure secrets management. Enables the various MCP servers that rely on privileged tokens to access their services (e.g. Buildkite, GitHub, SonarQube).
- **AI Coding Agents**: Sets up the AI coding agents in the devcontainer: goose (config, MCP servers and spec-first recipes) plus the Antigravity CLI.
- **Container Agent**: Every generated devcontainer brings up and registers its own a2a-goose agent (`<repo>-dev`), reached over the tailnet by the LiteLLM proxy; reuses the a2a-goose GitHub release channel, so the container has the same self-update path as a host.
- **Docker**: Adds Docker support for containerised builds and tooling.
- **Python DevContainer**: Sets up a VS Code DevContainer with Python environment.
- **Node.js DevContainer**: Sets up a VS Code DevContainer with Node.js environment.
- **SvelteKit**: Initializes a SvelteKit project with Svelte 5.
- **Ruff (Python code quality)**: Adds fast, zero-configuration Python linting with Ruff (rules live in pyproject.toml [tool.ruff]). Lint locally with `ruff check`. Requires a Python devcontainer. The generated CI pipeline also runs `ruff check`.
- **Dependabot**: Configures Dependabot for automated dependency updates.
- **Buildkite Integration**: Runs CI on a self-hosted Buildkite agent (Apple silicon) instead of a metered cloud fleet. The pipeline and its GitHub webhook are created during generation, so there is no manual "set up project" step. It can coexist with an existing CI provider, so a repository can migrate without a flag day.

## Setup

1. Clone the repository
2. Create a virtualenv and install the package with dev extras:

   ```bash
   python3 -m venv .venv
   . .venv/bin/activate
   pip install -e ".[dev]"
   ```

3. Run the checks:

   ```bash
   ruff check src tests
   pytest -v
   ```

### Checking the UI

`cd web && npm run check:ui` returns a cheap text verdict on a running server
instead of a screenshot. The script lives at `scripts/ui-check.mjs` in the
repo root, so the npm script reaches up for it with `../` — npm runs with its
CWD in `web/`, and a bare `scripts/ui-check.mjs` would resolve to
`web/scripts/`, which does not exist.

Tier 1 fetches the URL and asserts on the server-rendered HTML; tier 2 runs
the page in a real browser when a Chrome DevTools endpoint answers, and
reports console errors, failed requests and horizontal overflow. A run that
cannot reach a browser says so rather than claiming the console was clean.

`UI_BASE_URL` overrides the page URL (default `http://127.0.0.1:4173`) — point
it at the python server when you want to check the real serving path.

## Install

`install.py` does the whole thing in one shot: it clones or updates the
checkout, builds a venv on `/opt/homebrew/bin/python3.14`, `pip install -e .`,
writes `~/.devdash/config.json`, builds the frontend with the pinned npm, and
loads the LaunchAgent (`launchd/com.nickbrett1.devdash.plist`, `KeepAlive` with
a `ThrottleInterval` so a crash cannot thrash). Re-run it to update; it is
idempotent. `uninstall.py` boots the agent out and removes the plist, leaving
the checkout and the config behind.

It runs standalone, so a fresh Mac needs no clone first:

```bash
curl -fsSL https://raw.githubusercontent.com/nickbrett1/devdash/main/install.py | python3
```

`DEVDASH_PYTHON`, `DEVDASH_HOME`, `DEVDASH_WORKSPACES` and the three
`DEVDASH_SKIP_*` switches (`UPDATE`, `WEB`, `AGENT`) override the defaults.
The interpreter matters: macOS grants Accessibility to `realpath(sys.executable)`,
so the venv is built on the one binary already granted, and the window close
works under launchd.

The plist carries an explicit `PATH` because launchd hands a job a bare
environment, and `ProcessType Interactive` so the Accessibility grant that
window-closing needs is used the same way a foreground app's is. Verify what is
running with:

```bash
launchctl list | grep devdash     # label, last exit status, pid
curl -s http://$(tailscale ip -4):3990/healthz
```

## Doppler

This project uses Doppler for secrets from the shared `common` project
(config `dev`) — no per-repo Doppler project is created. First use (links
the shared project and `dev` config):

```bash
doppler setup --project common --config dev
```

If your repo needs app-specific secrets that shouldn't live in the shared
`common` project, regenerate it with the doppler capability set to
`projectStrategy: "new"` to get a dedicated project.

The Doppler CLI is installed in the devcontainer — it must be on PATH for the
VS Code extension and `doppler run` to work. Auth is persisted via the host
`~/.doppler` bind-mount.

### Env-var precedence (read this if `doppler run` hits the wrong project)

Doppler resolves its target as **environment variables > `doppler.yaml` >
`~/.doppler` scoped config**. If your shell — or the session that launched
the devcontainer (e.g. an agent runtime) — exports `DOPPLER_PROJECT` /
`DOPPLER_CONFIG` / `DOPPLER_ENVIRONMENT`, those silently override this
repo's `doppler.yaml` and every `doppler` command targets the wrong
project. The devcontainer's post-create setup pins this repo's context
(`common`/`dev`) in `~/.bashrc` and `~/.zshrc` and warns at
setup if resolution still mismatches. To force the correct context manually:

```bash
unset DOPPLER_PROJECT DOPPLER_CONFIG DOPPLER_ENVIRONMENT
doppler setup --no-interactive --project common --config dev
```

## The container's agent

This devcontainer brings up its own `a2a-goose` agent, registered in the hub as
`devdash-dev` - one agent per repo, so a restart reclaims the same entry
instead of adding a second one. Turns are billed through the LiteLLM proxy
configured in Doppler (`LITELLM_BASE_URL`).

```bash
scripts/agent-dev.sh start    # write secrets + config, fetch the launcher, run it
scripts/agent-dev.sh status   # running or not, the card URL, the log tail
scripts/agent-dev.sh stop     # SIGTERM, wait for a clean deregister, confirm gone
```

`start` runs from the devcontainer's post-start hook, so the agent is normally
already up when you arrive. It fails open: with no network on a first start it
prints why it did not start and leaves the project usable. Secrets come from
Doppler into `~/.config/a2a-goose/env` (mode 0600) and never into the image or
`containerEnv`.

## Dependencies

devdash is a front end over two CLIs that already do the work:

| Need | Comes from |
| ---- | ---------- |
| Container enumeration, live-session veto, stop | `devreap.containers` |
| Closing the VS Code window | `devreap.vscode` |
| Days since the last human build | `devreap.buildkite` |
| Clone / `devcontainer up` / open a window | `devopen.opener` |

Both are declared as **git dependencies pinned to a tag** (`pyproject.toml`),
so devdash is reproducible and a push to either repo cannot move it. Nothing
is forked or vendored: the container, URI and window logic has exactly one
home.

### Developing against local checkouts

While working on devdash you usually want live edits from `~/DevOpen/devopen`
and `~/DevOpen/devreap`. Overlay editable installs on top of the pins:

```bash
.venv/bin/pip install -e ~/DevOpen/devopen -e ~/DevOpen/devreap
```

### Re-pinning a tag

Bumping `@v0.1.2` → `@v0.1.3` in `pyproject.toml` and running
`pip install -e .` does **nothing**: pip sees the distribution name already
satisfied and leaves the old commit installed. Install the ref explicitly,
then confirm what you got:

```bash
.venv/bin/pip install --force-reinstall --no-deps \
    "devreap @ git+https://github.com/nickbrett1/devreap@v0.1.3"
.venv/bin/pip freeze | grep devreap   # shows the commit the tag resolved to
```

Symptoms of forgetting this are an `AttributeError` for a function you can see
in the checkout, or a `TypeError` for one whose signature you just changed.

Run the venv on **`/opt/homebrew/bin/python3.14`** and nothing else. Closing a
VS Code window goes through System Events, and macOS grants Accessibility to
the *interpreter* — specifically to `realpath(sys.executable)`. That Homebrew
3.14 binary is the one already granted; a venv built on it resolves through to
the same binary, so the grant carries over. A venv on any other Python gets a
fresh prompt for an interpreter you did not mean to bless.

### A window list of 0 usually means the screen is locked

Not a permission problem — that was the first conclusion drawn here and it was
wrong. Measured with the display awake, the venv python under `gui/501`:

    AXIsProcessTrusted:  True
    list_window_titles:  (['a2a-goose [Dev Container: ...]', ... 9 titles], None)

Accessibility is granted to the Cellar binary and — because TCC matches a path
entry on *realpath* — the venv inherits it, which is what makes
`/opt/homebrew/bin/python3.14` the right interpreter to build on. What misled
the first measurement is that **System Events returns `[]` with no error while
the screen is locked or asleep**, exactly as it does when no window is open.
(`screencapture` fails with "could not create image from display" in the same
state, which is how the two cases were told apart.)

The page no longer shows a window *count* — work happens over SSH inside the
container, so how many VS Code windows System Events can see says nothing
useful. But the ambiguity still matters, because the per-project `window_open`
flag is what decides whether a running row's `Open Window` is enabled. So
`/api/projects` carries `screen_locked` beside it, read straight from
`ioreg -n Root -d1` (`CGSSessionScreenIsLocked` / `IOConsoleLocked`, ~50 ms):
the window list alone cannot tell "nothing is open" from "nobody can see the
screen", and the probe can.

While the screen is locked `window_open` is answered a different way: from the
process list. Each attached VS Code window has a `Code Helper` process carrying
`--workspace-folder <path>`, and that argument is still there while the screen
is locked — so `projects._process_windows` matches those arguments against the
row paths (on the resolved path, since `workspaces_dir` is often a symlink) and
the meta says which source spoke:

    window_titles: 0, screen_locked: true, window_source: "processes"

That is not a nicety. `Open Window` sends `window: "if_missing"` and devopen
decides at launch by reading the *same* window titles, so on a locked screen
both probes were blind, agreed there was no window, and opened a second one on
top of the one already there. See "`Open Window` asks devopen to attach a window
only if there is none".

M2's Stop is still best-effort, but for the ordinary reason — a "save your
changes?" sheet can block a close — not because the LaunchAgent cannot see
windows.

## Access

There is no token, cookie or `?token=` URL. devdash binds to the tailnet
address and nothing else (see `config.bind_host()`: the configured `host`, else
`tailscale ip -4`, else `127.0.0.1` — never `0.0.0.0`), so the only thing that
can reach the port is a device on your tailnet. That bind *is* the access
control, and it is the whole of it: loopback on this host cannot reach the
server and there are no CORS headers, so a page in a browser has no route in
either. Bookmark `http://<tailnet-ip>:3990/` on the phone and you are done.

The residual risk is worth stating plainly: any other device on your tailnet
can reach these routes, including the mutating ones. If that ever matters, the
fix is an allow-list of tailnet identities, not a shared secret.

## The API

Read-only, GET:

| Route | Answer |
| --- | --- |
| `/healthz` | `{"status":"ok"}` |
| `/api/projects` | the joined rows — running, then stopped, then absent, each by name — plus `window_error`, `window_titles`, `screen_locked` and `window_source` (`system-events`, or `processes` while the screen is locked). Each row carries `mem_bytes`, the memory that container is using (null when it is not running), and `connection`, how to reach a running container on the tailnet (null otherwise), and `unmanaged` — true when the container's workspace is outside `workspaces_dir` (see "Which buttons a row offers") |
| `/api/status` | VM memory, the devcontainer footprint, and how many devcontainers are running versus how many exist. Both counts are over the devcontainers, so `running_count <= container_count`: `docker stats` sees unrelated containers too, and counting those once made "running" exceed the total |
| `/api/repos` | repos with no workspace here yet, plus a listing error if any |
| `/api/jobs/<id>` | one job's state and log |
| `/api/jobs` | the jobs still running |

Everything else is the SvelteKit build from `web/dist`. Static responses carry a
`Cache-Control` chosen by URL: an asset under `/_app/immutable/` has a content
hash in its name and never changes under that URL, so it is cached hard
(`max-age=31536000, immutable`); `index.html`, `tile.html` and the manifest keep
their names across builds, so they are `no-cache` and get revalidated. Without
that split the phone — and the NAS dashboard's iframe — would keep rendering the
previous build out of its own cache after a deploy, which reads as "the change
didn't land".

Mutating, POST only — a prefetcher or a back button must not be able to stop a
container, so no action is reachable by GET:

```bash
curl -X POST -H 'Content-Type: application/json' -d '{"force":true}' \
     "http://<tailnet-ip>:3990/api/projects/<name>/close"
```

`close` stops the container and closes its VS Code window. It refuses an
expensive mistake by default: if someone is sitting in the container
(`tmux`, `ssh`, a `who`-visible login) the answer is

```json
{"refused": true, "stopped": false,
 "detail": "live session (tmux: attached); pass force to stop anyway"}
```

— a `200`, because declining to act is a successful request. The two halves are
reported independently (`stopped`, `window_closed`) since a "save your changes?"
sheet can keep the window open while the RAM is reclaimed either way.

`close` also means "stop", never "remove": `docker stop` keeps the container
and its volumes, so `Start & Open` brings the same container straight back.

`close-window` is the window half alone — the container keeps running:

```bash
curl -X POST "http://<tailnet-ip>:3990/api/projects/<name>/close-window"
# {"name":"acme","window_closed":true,"container":"acme-dev","detail":"closed: acme"}
```

It has no `force` and no veto: nothing it does can end a session inside the
container. Like `close` it is best-effort on the window, and it still attempts
the close when the last poll saw `window_open: false` (System Events sees no
windows while the screen is locked). An absent container is not a refusal
either: a window that outlived its project is exactly the leftover this
endpoint exists to dismiss, so it answers with the window's own detail rather
than "no container to leave running".

`tailscale` starts registering a running container on the tailnet and answers
with the login URL:

```bash
curl -X POST "http://<tailnet-ip>:3990/api/projects/<name>/tailscale"
# {"name":"acme","started":true,
#  "url":"https://login.tailscale.com/a/xxxx","detail":"authenticate to finish"}
```

This is the step devopen can only take non-interactively with an authkey: bare
`tailscale up` prints a login URL and then *blocks* until a browser completes
the flow, which a server cannot do. So devdash runs it **detached inside the
container** instead — the URL lands in a file, the process keeps waiting, and
the phone opens the URL. Authentication then finishes on its own and the next
poll reads the container as connected. A container that is already registered
answers `{"started": false, "detail": "… already registered"}`.

`open` and `provision` take this same step automatically — and *wait* for it —
when the container has no authkey; this endpoint is the manual retry for a row
that is not on the tailnet after an open has finished. See "The Tailscale gate"
below.

### Which buttons a row offers

Every row carries the same five buttons in the same order — `Start`,
`Open Window`, `Stop`, `Close Window`, `Rebuild`. The second button reads
`Start & Open` on a row with no running container, because that is what it does
there: one job that starts the container and opens a window on it. What a row cannot do is **greyed out**, not
removed: a row that gains and loses buttons as the 30-second poll changes state
makes the thumb hunt for a button that moved, and a missing button reads the
same as a broken one. The `title` says why it is unavailable.

| state | window | screen | clickable |
|---|---|---|---|
| running | hidden | unlocked | `Open Window` `Stop` `Rebuild` |
| running | visible | unlocked | `Stop` `Close Window` `Rebuild` |
| running | either | locked | `Open Window` `Stop` `Rebuild` |
| stopped | hidden | either | `Start` `Start & Open` `Rebuild` |
| stopped | visible | either | `Start` `Start & Open` `Close Window` `Rebuild` |
| absent | hidden | either | `Start` `Start & Open` |
| absent | visible | either | `Start` `Start & Open` `Close Window` |

No button is emphasised: with every action on every row, enabled-versus-greyed
already says what can be done, and an accent just picks a favourite the row
does not have. `Start` is disabled on a running container — there is nothing to
start. `Stop` is disabled unless the container is **running**, because that
is the only row with RAM to reclaim; the API still accepts `close` on a stopped
container (it closes the leftover window and reports `stopped: true` for a stop
that had nothing to do), but a button named after memory, on a row using none,
is a promise it cannot keep. `Rebuild` is disabled with no container to
recreate.

A row can also be **unmanaged**: its container's workspace is not in devdash's
`workspaces_dir` — a second checkout of the same repo, or a workspace that was
moved. It is listed, and badged `unmanaged workspace`, because it is holding
RAM; `Stop` and `Close Window` act on the container that exists, while `Start`,
`Open Window` and `Rebuild` are greyed out and the server refuses them with the
two paths named. The alternative is worse than a refusal: the devcontainer CLI
names containers after the folder and devopen passes `--remove-existing-container`,
so an open for the managed path would delete the other checkout's container and
replace it with one mounting a different directory. For the same reason the
join matches containers to projects by resolved path, never by basename.

`Close Window` is the other half on its own: it closes the VS Code window and
leaves the container running, for when the window is in the way but the
container's ssh/mosh/agent work is not. It is enabled whenever devdash can
*see* a window — running, stopped or with no container at all (a stale window
outliving its container is exactly a case worth dismissing). It carries no
live-session veto: a live session lives in the container, and the container
survives. While the screen is locked the window may still be *known* (from the
process list) but System Events cannot touch it, so the button is greyed and
says so rather than offering a close that could only answer "no open window for
this workspace".

### `Start`: the container without a window (the default)

`Start` is the row's default action and leads the buttons — the same `open`
call with `{"window": false}`, which devopen answers by running everything up
to and including postStart, tailscale, sshd and the `mosh-ready` line, then not
launching VS Code. Nothing is opened on the Mac; the container is left running for ssh,
mosh, an agent, or a terminal. It is the right button while the screen is
locked (a window cannot attach then, but the tailnet still can), and the only
button that makes sense on a headless Mac.

Two consequences worth knowing. `Start` is greyed out on a container that is
already running — it can only reuse what is up — and `Open Window` is the live
action there. And a container started this way keeps running until `Stop`: the Dev
Containers extension stops a container when its window closes, and there is no
window to close.

The Provision picker carries the same choice as "Open a VS Code window when it
is ready" — unticked by default, so a new project is built and started without
a window unless the box is ticked.

### `Open Window` asks devopen to attach a window only if there is none

`running` and `window_open` are different facts, and the UI keeps them apart: a
container can be up with nothing attached (the Dev Containers extension stops a
container when its window closes, but a container started by a terminal, or one
whose stop failed while its window closed, will not), and that container is
exactly the one worth reopening. So on a running container the button says
`Open Window`: it attaches a window and reuses the container rather than
rebuilding it (`--fresh` is what rebuilds, and devdash never passes it unless
asked). On a project with no container the same button says `Start & Open`,
because there is nothing to attach to — the one job starts the container and
opens the window on it.

Both send `{"window": "if_missing"}`, and devopen makes that decision at
launch (it checks the live VS Code window titles; see devopen's README). That
is deliberate: this page's `window_open` is a poll-old snapshot, and using it
to decide was how a second window could appear — tap open on the phone seconds
after opening the project on the Mac, and the list had not caught up yet. The
snapshot still decides whether the button is *enabled*, because a window
devdash can see means there is nothing to attach; it no longer decides whether
the launch happens.

While the screen is locked, System Events reads every window as closed — and so
does devopen's launch-time check, which is why a window that really was open
could be opened twice. The rows answer differently there: `window_open` comes
from the VS Code process list (see "A window list of 0 usually means the screen
is locked"), so a window that exists greys the button out and explains itself in
the `title`, and `POST .../open` with `{"window": "if_missing"}` is refused
rather than left to devopen's blind check. A locked Mac with *no* window is
unchanged: `Open Window` and `Start & Open` work, which is the whole point of
the button on a phone.

### Jobs

`open` and `provision` run `devcontainer up`, which takes minutes on a first
build — longer than a phone's HTTP request, or the browser that made it, will
wait. So they do not answer with an outcome:

```bash
curl -X POST -H 'Content-Type: application/json' \
     -d '{"repo":"nickbrett1/acme"}' "http://<tailnet-ip>:3990/api/provision"
# 202 {"job_id":"42c6b745c9a7","kind":"provision","target":"nickbrett1/acme",
#      "state":"running","log":[], ...}

curl "http://<tailnet-ip>:3990/api/jobs/42c6b745c9a7"
# {"state":"failed","error":"ActionError: command failed (128): git clone …",
#  "log":["Cloning …","remote: Repository not found.", …], "running_for":0.5}
```

`state` is `running`, `done` or `failed`; `log` is the tail of devopen's own
output, which is the only thing that can explain a slow or failed build. A
second request for the same target is **`409`, not a queue** — a second
`devcontainer up` on a workspace already building would fight the first for the
same container name, and a phone would rather hear "already running" than wait
behind a build it did not start.

Jobs are not durable, deliberately. A restart loses them; `devcontainer up` is
the part you would have to redo anyway, so there is nothing to resume.

### Provision

`GET /api/repos` is the GitHub repos the configured account can see that have
**no workspace directory here yet**, so the picker never offers to provision
something already in the project list. The listing is a keychain lookup plus up
to three HTTPS calls through `curl`, cached for five minutes, and a listing
failure comes back as a message beside the answer rather than a 500 — the
picker still has something to show.

`open` hands off to `devopen.open_repo` (as does `provision`, whose only
difference is that it takes a *repository* rather than a project, because the
project does not exist yet). It registers the container on Tailscale whenever
devopen's config carries an authkey, and leaves `fresh`/`clean` off unless the
body asks for them: every one of devopen's prompts is a question a server
cannot answer, so it is a parameter with a safe default instead. `window` is
the same shape: absent means devopen's default (open a window), `false` is the
headless `Start`, and `"if_missing"` is what the UI's `Open Window` and
`Start & Open` send — attach a
window only when the workspace has none.

With an authkey, that is the whole story — devopen registers non-interactively
before it opens the window. Without one, `open`/`provision` do not skip the
step: after the container is up they run the same **tailscale gate** the CLI
takes mid-open. See below.

**Preflight: the repo must have a devcontainer config.** `devcontainer up`
exits 1 when neither `.devcontainer/devcontainer.json` nor
`.devcontainer.json` exists, and devopen only sees that exit code — so `open`
and `provision` check for the config first (for an existing workspace, before
devopen runs; for a fresh clone, when `devcontainer up` fails and the clone is
on disk) and answer with an `ActionError` that says which file to add and
where, instead of a bare "exit 1".

### The Tailscale gate (the step without an authkey)

The CLI can prompt "Register this container on Tailscale? [Y/n]" and then run
`tailscale up` in the foreground, standing still until a browser finishes the
login — so the window opens *after* the container has an address, and the
post-start hook can start the container agent. A server cannot prompt, and
answering `tailscale=False` (what devdash used to do with no authkey) skipped
the step entirely: the container came up logged out, `agent-dev.sh` could not
resolve an address, and the agent never started.

So the open/provision **job** takes that step itself:

1. after `devcontainer up`, it reads the container's tailscale state — the
   `BackendState` from `tailscale status --json`, never the human text. The
   text is not a contract, and the daemon-down message ("failed to connect to
   local tailscaled") is a plausible-looking status: reading it as connected
   is how a container came up "successfully" and never joined the tailnet;
2. `absent` with the binary present is not final either — tailscaled is
   usually still starting behind `devcontainer up`, so the gate waits for it
   (bounded, `tailnet.wait_for_tailscale`) before deciding;
3. if the container is on the tailnet (or has no tailscale), it is a no-op;
4. if it is `logged_out` — or the daemon starts and the node reconnects by
   itself, which needs no login at all — it starts `tailscale up` **detached**
   and puts the login URL on the job as `attention` — a real link the phone
   taps, not a URL left in the build log;
5. the job then **waits** (up to `actions.TAILSCALE_WAIT`, 10 minutes) for the
   login to complete, mirroring the CLI's block; and
6. once the container is connected, it re-runs the devcontainer's
   `postStartCommand` — as the container's own user, with the right `HOME` — so
   `agent-dev.sh` now finds an address and the agent starts.

A login that never completes is not a failure: after the timeout the job
finishes, the log says so, and the row still offers `Register` to retry. While
the job is waiting, its view shows the `attention` link as a tap target.

### Reaching a container

A running container's row carries a `connection` read from the container's own
tailscale state — one `docker exec` per running container, sampled like the
others so a poll is a join rather than a probe:

```json
{"state": "connected", "host": "acme", "user": "vscode",
 "ip": "100.97.165.122", "ssh": "ssh vscode@acme",
 "blink": "blink://host/?host=acme&username=vscode&port=22"}
```

`host` is the MagicDNS name devopen registers the container under (the workspace
basename), `user` is `remoteUser` from the devcontainer config, and `blink` is
the same `blink://` deep link devopen prints — rebuilt here from the container's
own facts, so it exists whether or not this particular `open` printed one. `ssh`
prefers the stable name over the IP, which changes on a re-register. `state` is
`connected` (Running *and* it has an address — a node without one is not
reachable and not claimed), `logged_out` (tailscale present, not on the
tailnet — the row offers `Register`, which starts the daemon if need be) or
`absent` (the daemon did not answer, or there is no tailscale in this
container at all).

### Why the first load is the slow one

The two read endpoints are joins over reads that are individually slow and
collectively repeated — measured on this machine, warm:

| Read | Cost | Why |
| --- | --- | --- |
| `docker ps -a` + 4 inspects per container | ~1.2s | ~40 CLI invocations |
| `docker stats --no-stream` | ~1.9s | it samples; there is no cheaper way |
| `active_session` per running container | ~0.25s | three `docker exec`s |
| `osascript` × 2 (System Events) | ~0.4s | one call per poll |

None of them is *wrong*, and none of them changes much between two polls thirty
seconds apart. So they are sampled, not awaited: `projects._Memo` serves the
last value immediately and refreshes behind it, which makes a poll a join over
cached samples. Two consequences worth knowing:

- a value can be one TTL stale (`_containers` 3s, the docker stats 15s), and a
  failed refresh keeps the last good value rather than blanking the page;
- anything that changes the world — a `close`, or a `devcontainer up` that has
  finished — calls `projects.invalidate()`, so the reload that follows an action
  never shows the state the action just changed.

The independent waits that *are* paid are paid in parallel: the System Events
calls and the per-container session probes run at once, so `rows()` costs the
slowest read rather than the sum. `serve()` warms the memos at startup, off the
request path, so a restart does not make the next poll pay for the first
sample.

## MCP

An agent can open, close and rebuild a container through the same server, over
MCP. The endpoint is `POST /mcp` on the ordinary port — `http://mac-studio:3990/mcp`
— and it is reachable exactly as everything else is: from the tailnet and
nowhere else (see **Access**). There is no token, and the endpoint is **off
until config says otherwise**, because this is a mutating surface an agent
drives:

```json
"mcp": {"enabled": true, "tools": []}
```

`tools: []` means the default set — every tool below **except
`provision_project`**. A non-empty list is an explicit allowlist that replaces
the default, so `provision_project` is reachable only by naming it. That one is
held back on purpose: provision builds an arbitrary repository's `Dockerfile`
as root, and this devcontainer mounts the host's `~/.ssh` and `~/.doppler`, so
"an agent may provision" is "an agent may run code with your credentials". Open,
close and rebuild act on projects that already exist and are trusted.

The tools are a projection of the same functions the page's buttons call — no
second implementation, and one job registry, so a build an agent starts is the
*job the phone polls*:

| Tool | Does | Annotations |
| ---- | ---- | ----------- |
| `list_projects` | the joined rows, as `/api/projects` | `readOnlyHint` |
| `get_status` | VM memory and the devcontainer counts | `readOnlyHint` |
| `get_job` | a job's state, log tail and `attention` | `readOnlyHint` |
| `open_project` | start/attach a container and open a window | — |
| `close_project` | stop it and close the window (live-session veto) | `destructiveHint` |
| `close_window` | close the window, leave the container running | — |
| `rebuild_project` | delete the container and rebuild it | `destructiveHint` |
| `register_on_tailnet` | the manual Tailscale retry | — |
| `provision_project` | clone + build a repo not here yet | `destructiveHint`, off by default |

Long actions answer with a `job_id` to follow with `get_job`, exactly as the
HTTP jobs do; `get_job` takes a `wait_seconds` (capped at 120) so a caller can
block a little instead of polling. A job that needs a human — a Tailscale login
with no authkey — carries its login URL as `attention`, for the agent to hand
over; that is the same link the phone's job view shows.

A refusal is an `isError: true` result, not a REST `200`: the consumer is a
model, and it should **report** "a live session is attached" rather than narrate
success. `destructiveHint` is stated on every tool because MCP defaults it to
true — `open` is not destructive, `rebuild` is, and a client that honours the
hint can prompt before a rebuild. `clean` is never exposed: `rebuild` recreates
a container, `clean` deletes your uncommitted work, and no agent gets the
second.

Point a client at it directly:

```jsonc
// .agents/mcp_config.json
"devdash": { "serverUrl": "http://mac-studio:3990/mcp" }
```

MCP is JSON-RPC 2.0 over one stateless POST — no session, no SSE, no dependency
— which is why the endpoint is a route on the server that already exists rather
than a second process with its own idea of what is running.

## The UI is ui-registry blocks

The page is not bespoke markup any more: it is four blocks from
[@nb/ui-registry](https://github.com/nickbrett1/ui-registry) plus this app's
layout, and `web/src/lib/StatusStrip.svelte` — the strip that used to be copied
into the page and the tile by hand — is gone.

| Where | Block | Why that one |
| --- | --- | --- |
| the VM summary (page and `/tile.html`) | `meter-strip` | A ratio against a ceiling: the bar *is* the fact, and `stat-strip` cannot express it. |
| the project list, and the provision picker | `action-list` | One row per thing you *operate*: state, what it is holding, and the actions valid for that row right now. |
| the job view | `log-view` | A `pre` with a head, a notice and an action row; the pane is bound back so this page keeps its follow-the-tail behaviour. |

The blocks are **vendored** into `web/src/lib/components/nb/` (this app has no
Tailwind and no shadcn-svelte, so installing them means copying the `.svelte`
files), and the house theme is `web/src/app.css`: colour, type and base
elements, with this app's own decisions in the section at the foot. Adopting the
theme is what replaced the hardcoded `#161923`/`#3b4152`/`#94a3b8` palette.

Two checks keep the copy honest, both in the pipeline:

```bash
COMPONENTS_REGISTRY_URL=… node scripts/check-nb-blocks.mjs   # are the bytes still 1.14.0's?
node scripts/check-tokens.mjs web/src --theme web/src/app.css  # does every file name roles, not values?
```

`.nb-registry.json` names the release the copies came from. An edited block
fails the first check (the next `add --overwrite` would silently revert it); a
newer upstream release only prints a notice, because upgrading is a decision.
The second check allows literal colours in exactly one file — the theme above —
and fails any other file that writes `#fdba74` where it meant `var(--warn)`.

One thing the theme deliberately leaves to the app: `--tap`, the height of a
control. The house default is 2rem, right for a desktop and wrong under a
thumb, so this app raises it to 2.75rem in `web/src/app.css`.

## On a phone

The page is installable (a manifest, a `standalone` display mode and an
apple-touch icon in `web/static`), pulls to refresh, and keeps every control at
the 44 px minimum. The manifest is fetched same-origin, so `start_url: "/"`
keeps the installed app pointed at the same tailnet URL you opened.

A running project's row carries its tailnet state and, when it is on the
tailnet, an **ssh** target built from the container's own tailscale state and
`remoteUser` — the same name devopen would print. When a container has
tailscale but is not registered, the row offers `Register`, which answers with
the login URL to open from the phone; when the daemon is not up at all it says
`tailscale off` and still offers `Register`, because starting it is what
Register does.

That is also why `open` itself registers Tailscale when devopen's config
carries an authkey: reaching a project from the phone is most of the point of
opening it from the phone — ssh, a terminal app or VS Code all need a name to
aim at — and `tailscale up` without a key wants a browser a server cannot
provide. No key means the open job stops and shows the login link, and waits for
it, rather than asking a browser the server cannot offer.

When `open` or `provision` starts a job, the log opens as its own full-screen
view (a `New window` link hands it to its own browser tab, `?job=<id>`), and it
**follows its tail**: newest line on screen, until you scroll up to read back,
which stops the follow until you return to the bottom. The first build is
minutes of output and was previously a small box below the project list, which
on a phone meant scrolling to find it and again to keep up.

There are no CLI shims here. `devdash` is a server, installed as a LaunchAgent
(`install.py`), so there is nothing for a `pip install` to shadow.

## The card on the NAS dashboard

`deploy/homepage-services.yaml` is the [Homepage](https://gethomepage.dev)
entry for devdash, for the **Activity** group of the dashboard on the NAS. It
is a service with an `href` (the click target, the full page) plus an `iframe`
widget pointing at `/tile.html`.

`/tile.html` is a route that renders the `meter-strip` block and nothing else, so the
card carries exactly the same summary as the top of the page — the VM memory
meter with used *and* total, the devcontainer footprint, and the running/total
devcontainer counts — and cannot drift from it. A `customapi` widget was the first
attempt: it is a fixed list of label/value pairs, so it had no room for the
meter and could not show the total, only what is in use.

Both the iframe and the `href` are read by the **browser**, so both need a
tailnet route from the device looking at the dashboard; devdash binds to the
tailnet IP only, so the card opens from tailnet clients and fails from LAN-only
ones. `siteMonitor` is the exception — fetched server-side by the NAS, which
cannot resolve `mac-studio` (its only nameserver is the LAN router).

Homepage hot-reloads `services.yaml`, so no container restart is needed. The block in
`deploy/homepage-services.yaml` is indented to the NAS file's own style — group
items at four spaces, their keys at eight — so it can be pasted in unchanged.

## Generated by genproj

This project was generated using the genproj tool.
