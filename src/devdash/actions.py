"""Open and close a project. The mutating half of devdash.

Two differences from the CLIs this reuses, both because devdash is a server
with no terminal:

  * **There is no tty, so there are no prompts.** devopen asks about rebasing,
    removing untracked files, and registering tailscale; devreap refuses to
    stop a container someone is sitting in. Every one of those becomes an
    explicit request parameter with a safe default, never a question we cannot
    ask.
  * **The live-session veto is honoured, and overridable.** A phone must be
    able to say "yes, I know" — that is `force` — but the default is to refuse
    and say why, because a mis-tap that kills a live session is silent while a
    refusal is not.
"""

import os
import shlex
import subprocess
import threading

from devopen import config as devopen_config
from devopen import opener
from devreap import config as reap_config
from devreap import containers, vscode

from . import tailnet

# Mirror devopen's one-shot, non-destructive path. `fresh` would delete an
# existing container and rebuild it (a prompt on the CLI), `clean` would blow
# away untracked files (another prompt); both stay off unless a caller asks.
SAFE = {"fresh": False, "clean": False}


class ActionError(RuntimeError):
    """A request devdash will not carry out — the caller's fault, so a 4xx."""


def _row(name):
    """The project row for `name`, or raise. Reuses the same join the list
    uses, so an action can never act on a project the UI did not show — and a
    name typed by hand resolves through exactly the same rules."""
    from . import projects

    rows, _ = projects.rows(probe_builds=False)
    for row in rows:
        if row["name"] == name:
            return row
    raise ActionError(f"unknown project '{name}'")


def _log_collector(limit=40):
    """An on_log sink that keeps the tail of the output. devopen's functions
    log a line at a time; a server has nowhere to print them, so they become
    the response's `log` field instead of the LaunchAgent's stderr."""
    lines = []

    def on_log(line):
        lines.append(str(line))
        del lines[:-limit]

    return lines, on_log


def close_project(name, force=False):
    """Stop the container and close its VS Code window.

    Best-effort on the window and precise about it: a "save your changes?"
    sheet can keep a window open, and the container is stopped either way.
    Reporting which half succeeded is the honest answer; failing the whole
    request would leave the caller unsure whether RAM was reclaimed.
    """
    row = _row(name)
    if row["state"] == "absent":
        return {"name": name, "stopped": False, "window_closed": False,
                "detail": "no container to stop"}

    if row["live_session"] and not force:
        return {"name": name, "stopped": False, "window_closed": False,
                "refused": True,
                "detail": f"live session ({row['live_evidence']}); "
                          f"pass force to stop anyway"}

    container = row["container"]
    stop_detail = ""
    if row["state"] == "running":
        stopped, stop_detail = containers.stop(container)
    else:
        # Already stopped. Not a failure, and there is nothing to reclaim — but
        # the window is still worth closing, which is the whole point of
        # treating the two halves separately.
        stopped = True

    # Always attempt the window close, even when `window_open` is false. System
    # Events reports no windows while the screen is locked, so a false here
    # does not mean there is nothing to close — and close_workspace_window
    # answers "no open window for this workspace" cheaply when there truly
    # is none.
    closed, window_detail = vscode.close_workspace_window(row["path"])

    # The window is the half that can half-fail, so its detail is the default
    # answer. The stop's own output only earns a mention when the stop is what
    # went wrong — otherwise every successful close would read like a log line.
    detail = window_detail
    if not stopped and stop_detail:
        detail = f"container: {stop_detail}"
        if window_detail:
            detail += f" | window: {window_detail}"
    return {"name": name, "stopped": stopped, "window_closed": closed,
            "container": container, "detail": detail}


def close_window(name):
    """Close the project's VS Code window, leaving its container running.

    The other half of `close_project`, on its own: useful when the container
    is doing work for ssh, mosh or an agent and only the window must go. There
    is no live-session veto here — closing a window does not stop the
    container, so anything attached inside it survives.

    No container is not a reason to refuse: a window outliving its container
    (the project was reaped, or the container was deleted while the window
    stayed) is exactly the leftover this action exists to dismiss. The page
    offers the button whenever devdash can *see* a window, so an absent
    project must not answer "no container to leave running" without trying.
    """
    row = _row(name)

    # Attempt the close even when `window_open` is false: System Events reports
    # no windows while the screen is locked, so a false here does not mean
    # there is nothing to close — and the call answers "no open window for this
    # workspace" cheaply when there truly is none.
    closed, detail = vscode.close_workspace_window(row["path"])
    return {"name": name, "window_closed": closed,
            "container": row["container"], "detail": detail}


def open_project(name, fresh=None, clean=None, window=None, on_log=None,
                 on_attention=None):
    """Clone if needed, `devcontainer up`, and open the window.

    `window` is devopen's `open_window`:

      * `None` (default) — open a window, devdash's ordinary Open;
      * `False` — start/reuse the container *without* a window (Start): the
        right call while the Mac's display is asleep or locked, or when the
        container is only wanted for ssh/mosh/agents. It keeps running until
        Stop (or Close Window), since no window's closing stops it;
      * `"if_missing"` — attach a window only when this workspace has none.
        The check happens at launch, inside devopen, so a `window_open` value
        that is a few seconds stale cannot cause a second window.

    devopen's open_repo already does all of this — including cloning when the
    workspace is missing, which is why M3's provision flow is mostly a matter
    of pointing at a repo that has no workspace directory yet.
    """
    row = _row(name)
    _preflight_open(row)
    _refuse_duplicate_window(row, window)
    # `on_log` is how a job streams this to a phone; without one the tail of
    # the output rides along in the response instead, which is what a direct
    # call (and every test) wants.
    lines, collect = _log_collector()
    sink = on_log or collect
    uri = _open(row["name"], _workspaces_dir(row), sink,
                fresh=fresh, clean=clean, window=window)
    result = {"name": name, "uri": uri, "log": lines}
    if window is False:
        result["started_only"] = True
    tail = tailscale_gate(name, sink, on_attention)
    if tail is not None:
        result["tailscale"] = tail
    return result


def _preflight_open(row):
    """Refuse an open that would build the wrong container, before it builds it.

    Two ways the join can make `Open` mean the wrong thing, both cheaper to
    explain now than to discover after a multi-minute image build:

      * **The row is an unmanaged container.** Its workspace is a second
        checkout, or a directory that moved out of `workspaces_dir`. Anything
        devopen built for it would be built *here*, at `row['path']`, not at the
        path the container actually mounts — so Start/Open/Rebuild are refused
        and only Stop and Close Window (which act on the container that exists)
        are offered.
      * **Another container already owns this name, from another path.** The
        devcontainer CLI names containers after the folder, and devopen passes
        `--remove-existing-container`; so a build for this row would remove that
        other checkout's container and create one bind-mounting this path. That
        is not an open, it is a half-uninstall of a different workspace. Refuse
        and say which path the existing container belongs to.
    """
    from . import projects

    name = row["name"]
    if row.get("unmanaged"):
        raise ActionError(
            f"'{name}' is a container for {row['path']}, which is not in the "
            f"workspaces directory devdash manages. Stop and Close Window work "
            f"on it; Start, Open Window and Rebuild would build a container for "
            f"a different path under the same name, so they are refused.")

    # Only an absent row can collide: if this path has a container of its own,
    # the name is already taken by it and nothing else can hold it.
    if row["state"] != "absent":
        return
    here = projects._resolved(row["path"])
    try:
        devcontainers = containers.list_devcontainers()
    except Exception:  # noqa: BLE001 — a docker fault must not fail an open by itself
        return
    for c in devcontainers:
        if os.path.basename((c.get("workspace") or "").rstrip("/")) != name:
            continue
        if projects._resolved(c["workspace"]) == here:
            continue
        other = c["workspace"]
        raise ActionError(
            f"a container named '{c['name']}' already belongs to {other}, not "
            f"{row['path']}. The devcontainer CLI names containers after the "
            f"folder, so building here would remove that container and replace "
            f"it with one that mounts this path. Move or delete one of the two "
            f"checkouts (or the other container) first.")


def _refuse_duplicate_window(row, window):
    """Refuse `if_missing` when a window provably exists and nothing can see it.

    `window_open` is already the honest answer — while the screen is locked the
    join fills it from the process list (projects._process_windows), so it is
    true for a window System Events cannot show. devopen's own `if_missing`
    check cannot see that window either, and would open a second one; so when
    the screen is locked and a window is known to exist, the request stops here
    instead of letting devopen guess.

    Unlocked, this stays out of the way: System Events and devopen agree there,
    and a stale `window_open` is what `if_missing` exists to absorb.
    """
    from . import screen

    if window != "if_missing" or not row.get("window_open"):
        return
    if not screen.locked():
        return
    raise ActionError(
        f"a VS Code window is already open for {row['name']}. The screen is "
        f"locked, so neither devdash nor devopen can see it to check — opening "
        f"now would stack a second window. Unlock the Mac and use Open Window, "
        f"or Close Window once it is unlocked.")


def provision(repo, on_log, fresh=None, clean=None, window=None,
              on_attention=None):
    """Clone, build and open a repo that has no workspace here yet.

    The only real difference from `open_project` is the *input*: a repository
    (`owner/name` or a URL) rather than a project name, because the project
    does not exist yet — that is the whole point. `open_repo` clones when the
    directory is missing, so the flow is genuinely the same code path.
    """
    repo = (repo or "").strip()
    if not repo:
        raise ActionError("a repository is required")

    expanded = opener.normalize_repo(repo)
    if not expanded:
        raise ActionError(f"could not read '{repo}' as a repository")
    name = opener.repo_dir_name(expanded)

    cfg = reap_config.load()
    workspaces = cfg.get("workspaces_dir")
    uri = _open(expanded, workspaces, on_log, fresh=fresh, clean=clean,
                window=window)
    result = {"name": name, "repo": expanded, "uri": uri}
    if window is False:
        result["started_only"] = True
    tail = tailscale_gate(name, on_log, on_attention)
    if tail is not None:
        result["tailscale"] = tail
    return result


def register_tailscale(name, on_log=None, on_attention=None, wait=None):
    """Register a running container on the tailnet, and start its agent.

    The manual counterpart to the gate open/provision run. It is a job because
    it *waits*: `tailscale up` blocks until a browser finishes the login, and an
    HTTP request must not. The phone opens the URL from the job's `attention`
    and the job completes on its own, then re-runs the post-start hook so the
    container agent starts — including on a container that was already on the
    tailnet but whose agent had not come up.
    """
    row = _row(name)
    if row["state"] != "running":
        raise ActionError(f"{name} is not running — open it first")
    sink = on_log or (lambda line: None)
    result = tailscale_gate(name, sink, on_attention, wait=wait, force_agent=True)
    if result is None:
        state = tailnet.facts(row["container"])["state"]
        detail = ("no tailscale in this container" if state == "absent"
                  else "no container to register")
        return {"name": name, "state": state, "started": False, "url": None,
                "detail": detail}
    if result.get("state") == "absent":
        # The gate found the container but tailscale has no state yet, so it did
        # not start anything. Report that honestly instead of a `started` that
        # claims a registration that never began.
        return {"name": name, "started": False, "url": None, **result}
    return {"name": name, "started": True, **result}


# How long an open/provision job will stand still waiting for someone to finish
# the Tailscale login. Long enough for a phone to open the URL and authenticate
# (the CLI waits forever; a server should not), short enough that an ignored
# prompt does not hold a job — and its 409 — open all afternoon.
TAILSCALE_WAIT = 600


def tailscale_gate(name, on_log, on_attention=None, wait=None, force_agent=False):
    """The step the CLI takes mid-open: join the tailnet before finishing.

    devopen prompts on a tty and runs `tailscale up` in the foreground, so the
    window opens *after* the container has an address and the post-start hook
    can start its agent. A server cannot prompt, and answering `tailscale=False`
    (what devdash used to do without an authkey) skipped the step entirely —
    the container came up logged out, `agent-dev.sh` could not resolve an
    address, and the agent never started.

    So do it here: register detached, hand the URL to the phone, *wait* for the
    login to complete, then re-run the post-start hook so the agent starts now
    that an address exists.

    Returns None only when there is nothing to do at all — no running
    container, or an already-connected one with no `force_agent` — so an
    open/provision can tell "skipped" from "did something". Every other path
    returns a result *and* speaks: a container whose tailscale is not up yet,
    or a `register` that came back without a URL, now logs a line and sets
    `attention` instead of returning None into silence. `force_agent` makes an
    already-connected container re-run its post-start hook anyway — the manual
    retry wants that, because a container registered on an earlier run (or whose
    agent failed this run) is exactly the case it is there to fix;
    `postStartCommand` is idempotent, so it is safe.
    """
    container = _container_for(name)
    if not container or not container.get("running"):
        return None
    cid = container["id"]
    state = tailnet.facts(cid)["state"]
    if state == "absent" and tailnet.present(cid):
        # Absent is not final: the container has the binary, but tailscaled is
        # usually still starting behind `devcontainer up` — or was never
        # started at all. Waiting alone cannot fix the second case, and the
        # second case is ordinary: devopen reuses a stopped container with
        # plain `docker start` (which does not run postStartCommand), and
        # devdash passes tailscale=False when no authkey is configured, so
        # devopen's own daemon start is skipped too. Start it, then wait.
        on_log("[devdash] tailscale: starting tailscaled in the container")
        state = tailnet.ensure_daemon(cid)
        if state == "connected":
            # The daemon was not running, which is what a plain `docker start`
            # leaves behind (it does not run postStartCommand) — so the rest of
            # that hook, sshd/socat/the container agent, did not run either.
            # postStartCommand is idempotent, so re-run it now that the
            # container is on the tailnet. Without this, the gate returning
            # None for a "connected" node would leave the container reachable
            # only if something else happened to start those.
            started, detail = start_agent(cid, container["workspace"], on_log)
            on_log(f"[devdash] agent: {detail}")
            return {"state": "connected", "url": None, "connected": True,
                    "agent_started": started, "detail": detail}
        if state == "absent":
            on_log("[devdash] tailscale: the daemon is still not answering")
    if state == "absent":
        # Do not fall through to `tailscale up` (with no daemon to talk to it
        # would only fail), but do not return None into silence either: the
        # phone saw an ordinary build log with no hint that a registration step
        # even exists. Say what is happening, and point at the tile's Register
        # button — which now starts the daemon and completes the job, rather
        # than reporting "no tailscale" and doing nothing.
        has_tailscale = tailnet.present(cid)
        detail = ("Tailscale isn't reachable in this container yet — "
                  "tap Register to start it" if has_tailscale
                  else "No Tailscale in this container")
        on_log(f"[devdash] tailscale: {detail}")
        if on_attention:
            on_attention({"kind": "tailscale", "url": None, "host": name, "detail": detail})
        return {"state": "absent", "url": None, "connected": False, "detail": detail}
    if state == "connected":
        if not force_agent:
            return None
        started, detail = start_agent(cid, container["workspace"], on_log)
        on_log(f"[devdash] agent: {detail}")
        return {"state": "connected", "url": None, "connected": True,
                "agent_started": started, "detail": detail}

    result = tailnet.register(cid, name)
    url = result.get("url")
    on_log(f"[devdash] tailscale: {result['detail']}")
    if not url and tailnet.facts(cid)["state"] == "connected":
        # No URL is not the same as no registration: a node with persisted
        # state reconnects as soon as its daemon starts, with nothing for the
        # user to tap. Ask the container instead of reporting a failure.
        started, detail = start_agent(cid, container["workspace"], on_log)
        on_log(f"[devdash] agent: {detail}")
        return {"state": "connected", "url": None, "connected": True,
                "agent_started": started, "detail": result["detail"]}
    if not url:
        # `register` ran but no login URL surfaced: `tailscale up` failed, or a
        # previous run is still mid-login and refused to start again. Either way
        # the phone has nothing to tap, so say so and set attention rather than
        # returning a result the UI would show as a plain "logged out" — the
        # tile keeps its Register button, and a silent return here reads as a
        # hang.
        detail = (f"Tailscale did not give a login URL for {name} — "
                  "tap Register to try again")
        on_log(f"[devdash] tailscale: {detail}")
        if on_attention:
            on_attention({"kind": "tailscale", "url": None, "host": name, "detail": detail})
        return {"state": "logged_out", **result, "detail": detail}

    on_log(f"[devdash] tailscale: open {url} to authenticate; this job waits, then starts the agent.")
    if on_attention:
        on_attention({
            "kind": "tailscale",
            "url": url,
            "host": name,
            "detail": f"Authenticate {name} on the tailnet to finish",
        })

    if not tailnet.wait_connected(cid, TAILSCALE_WAIT if wait is None else wait):
        on_log("[devdash] tailscale: still logged out — the container agent will not start "
               "until the container is on the tailnet.")
        return {"state": "logged_out", "url": url, "connected": False,
                "detail": "still waiting for the tailnet login"}

    on_log("[devdash] tailscale: authenticated.")
    started, detail = start_agent(cid, container["workspace"], on_log)
    on_log(f"[devdash] agent: {detail}")
    return {"state": "connected", "url": url, "connected": True,
            "agent_started": started, "detail": detail}


HOOK_TIMEOUT = 300


def start_agent(container_id, workspace, on_log=None):
    """Re-run the container's post-start hook so its agent starts.

    The agent is started by `postStartCommand`, which `devcontainer up` already
    ran once — too early, before the container had a tailnet address, so
    `agent-dev.sh` refused to start it. Re-running the hook now is what the CLI
    gets for free by registering before it opens the window (the extension
    re-runs postStart on attach). Best-effort: a project is usable without an
    agent, so a failure is a detail, not an ActionError.

    It runs as the container's *own* user with the right HOME, not the
    `remoteUser` default — this repo's user is `node`, and `docker exec -u
    vscode` would fail while `-u node` without HOME would write the agent's
    config to the wrong place.

    `on_log` streams the hook's own output as it runs, one `[hook]` line each.
    A hook that installs or updates things can take minutes, and a job log that
    shows only the summary is indistinguishable from a hang.
    """
    config = _devcontainer_config(workspace)
    command = _post_start_command(config)
    if not command:
        return False, "no postStartCommand to re-run; start the agent by hand if needed"
    user, home = _container_user(container_id, config, workspace)
    argv = [containers.DOCKER, "exec"]
    if user:
        argv += ["-u", user]
    if home:
        argv += ["-e", f"HOME={home}"]
    workdir = config.get("workspaceFolder")
    if isinstance(workdir, str) and workdir:
        argv += ["-w", workdir]
    argv += [container_id] + command
    try:
        proc = subprocess.Popen(argv, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, bufsize=1)
    except OSError as e:
        return False, f"could not re-run the post-start hook: {e}"

    # Read the pipe as it fills (that is what streaming means) and stop it from
    # holding the job open forever: a watchdog, because wait(timeout=...) cannot
    # interrupt a blocking read.
    timed_out = threading.Event()

    def _kill():
        timed_out.set()
        proc.kill()

    timer = threading.Timer(HOOK_TIMEOUT, _kill)
    timer.daemon = True
    timer.start()
    lines = []
    try:
        for raw in proc.stdout:
            line = raw.rstrip()
            if not line:
                continue
            lines.append(line)
            del lines[:-20]  # keep the tail for the failure detail
            if on_log:
                on_log(f"[hook] {line}")
    finally:
        timer.cancel()
    code = proc.wait()
    if timed_out.is_set():
        return False, f"the post-start hook was still running after {HOOK_TIMEOUT}s — stopped it"
    if code != 0:
        last = lines[-1] if lines else ""
        return False, f"the post-start hook exited {code}" + (f": {last}" if last else "")
    return True, "re-ran the post-start hook so the container agent starts"


def _devcontainer_config(workspace):
    """The workspace's devcontainer config as a dict, or {}. Same two paths the
    devcontainer CLI reads."""
    import json

    for path in (os.path.join(workspace, ".devcontainer", "devcontainer.json"),
                 os.path.join(workspace, ".devcontainer.json")):
        if os.path.isfile(path):
            try:
                with open(path, encoding="utf-8") as f:
                    config = json.load(f)
            except (OSError, ValueError):
                return {}
            return config if isinstance(config, dict) else {}
    return {}


def _post_start_command(config):
    """`postStartCommand` from a devcontainer config, as argv.

    The string form (what the generator writes) runs through a shell; the array
    form is already argv. Anything else — an absent key, an object — is no
    command, because guessing one would run the wrong thing in someone's
    container.
    """
    command = config.get("postStartCommand")
    if isinstance(command, str) and command.strip():
        return ["sh", "-lc", command]
    if isinstance(command, list) and command and all(isinstance(a, str) for a in command):
        return command
    return None


def _container_user(container_id, config, workspace):
    """(user, home) for the container's working user, or (None, None) to let
    docker pick. `remoteUser` wins, then the container's configured `User`
    (what the devcontainer CLI actually runs it as), then the owner of the
    workspace folder. The `stat` guess is last because Docker Desktop's virtiofs
    can show the workspace as `root` to a root process even when it is not —
    the configured user is the truth the post-start hook saw."""
    name = config.get("remoteUser")
    if not (isinstance(name, str) and name):
        name = _container_config_user(container_id)
    if not (isinstance(name, str) and name):
        workdir = config.get("workspaceFolder") or ("/workspaces/" + os.path.basename(workspace.rstrip("/")))
        out = _exec_root(container_id, f"stat -c %U {shlex.quote(workdir)} 2>/dev/null")
        name = (out or "").strip() or None
    if not name:
        return None, None
    home = (_exec_root(container_id, f"getent passwd {shlex.quote(name)} 2>/dev/null | cut -d: -f6") or "").strip()
    if not home and name != "root":
        home = f"/home/{name}"
    return name, home or None


def _container_config_user(container_id):
    """The user the container is configured to run as (`Config.User`), or ''. The
    devcontainer CLI sets this to `remoteUser` (or the image's user), so it is the
    user `postStartCommand` ran as — the dependable answer when the config does
    not spell out a `remoteUser` and the workspace owner is misleading."""
    try:
        r = subprocess.run(
            [containers.DOCKER, "inspect", "-f", "{{.Config.User}}", container_id],
            capture_output=True, text=True, timeout=30, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return (r.stdout or "").strip()


def _exec_root(container_id, script, timeout=30):
    """Run a shell string in the container as root; '' on any failure."""
    try:
        r = subprocess.run(
            [containers.DOCKER, "exec", "-u", "root", container_id, "sh", "-c", script],
            capture_output=True, text=True, timeout=timeout, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return r.stdout or ""


def _container_for(name):
    """The devcontainer whose workspace is `<name>`, or None. Reads docker
    directly rather than the cached list the UI sampled: an open or provision
    has just changed that list, and this needs the container it made."""
    try:
        for c in containers.list_devcontainers():
            if os.path.basename((c.get("workspace") or "").rstrip("/")) == name:
                return c
    except Exception:  # noqa: BLE001 — the gate is best-effort; a docker fault must not fail an open
        return None
    return None


def _open(repo_ref, workspaces_dir, on_log, fresh=None, clean=None,
          window=None):
    """The one call into devopen, shared by open and provision.

    `window=None` keeps devopen's default (open a window); `False` is the
    headless start. It is passed as `open_window`, devopen's own name for the
    decision — devdash does not re-implement it.
    """
    opts = dict(SAFE)
    if fresh is not None:
        opts["fresh"] = bool(fresh)
    if clean is not None:
        opts["clean"] = bool(clean)
    if window is not None:
        if window not in (True, False, "if_missing"):
            raise ActionError(
                f"window must be true, false or 'if_missing' (got {window!r})")
        opts["open_window"] = window
    _preflight_devcontainer_config(repo_ref, workspaces_dir)
    try:
        return opener.open_repo(
            repo_ref,
            workspaces_dir=workspaces_dir,
            tailscale=_should_register_tailscale(),
            on_log=on_log,
            **opts,
        )
    except opener.DevopenError as e:
        # A repo cloned for the first time had no folder to preflight, so the
        # missing-config case is caught here instead: devopen has cloned by
        # now, and the CLI's bare "exit 1" can be replaced with what to do.
        if _devcontainer_config_missing(repo_ref, workspaces_dir):
            raise ActionError(_missing_config_message(repo_ref, workspaces_dir)) from e
        raise ActionError(str(e)) from e


# The two paths the devcontainer CLI reads, in the order it reads them.
_DEVCONTAINER_CONFIGS = (
    os.path.join(".devcontainer", "devcontainer.json"),
    ".devcontainer.json",
)


def _workspace_folder(repo_ref, workspaces_dir):
    """Where devopen will put (or has put) this repo: `<workspaces_dir>/<name>`."""
    if not workspaces_dir:
        return None
    name = opener.repo_dir_name(opener.normalize_repo(repo_ref) or repo_ref)
    return os.path.join(workspaces_dir, name)


def _devcontainer_config_missing(repo_ref, workspaces_dir):
    """True when the workspace exists and has neither devcontainer config path.

    Only an affirmative check: a workspace that is not on disk yet (a fresh
    provision, before devopen clones) is not "missing" — it is unknown.
    """
    folder = _workspace_folder(repo_ref, workspaces_dir)
    if not folder or not os.path.isdir(folder):
        return False
    return not any(os.path.isfile(os.path.join(folder, p))
                   for p in _DEVCONTAINER_CONFIGS)


def _missing_config_message(repo_ref, workspaces_dir):
    folder = _workspace_folder(repo_ref, workspaces_dir) or repo_ref
    name = os.path.basename(folder.rstrip("/")) or repo_ref
    return (
        f"'{name}' has no devcontainer config, so `devcontainer up` exits 1 "
        f"(no message beyond that). Add .devcontainer/devcontainer.json (or "
        f".devcontainer.json) to the repository, then open it again — looked in "
        f"{folder}.")


def _preflight_devcontainer_config(repo_ref, workspaces_dir):
    """Refuse an open/provision of an existing workspace with no config.

    `devcontainer up` fails with exit 1 when neither
    `.devcontainer/devcontainer.json` nor `.devcontainer.json` exists; devopen
    only sees the CLI's exit code, so the caller got "devcontainer up failed
    (exit 1)" with nothing to act on. Checking here costs one `stat` and keeps
    a repo that cannot open from starting a build at all.

    A workspace that does not exist yet is left to devopen to clone; the
    after-failure check in `_open` covers it once the clone is on disk.
    """
    if _devcontainer_config_missing(repo_ref, workspaces_dir):
        raise ActionError(_missing_config_message(repo_ref, workspaces_dir))


def _should_register_tailscale():
    """Whether `open` should also put the container on the tailnet.

    devopen treats `None` as "ask", which a server cannot do, and `False` as
    "never" — but never was wrong. Registering is not a side effect here, it is
    most of the point: the reason to open a project from a phone is to reach it
    from the phone, which means ssh, a terminal app, or VS Code, all of which
    need a MagicDNS name.

    `tailscale up` without an authkey prints a login URL that needs a browser,
    which is no use from a server — so this is True only when devopen can log
    in non-interactively: a static `tailscale_authkey` in devopen's config, or
    an OAuth client (`tailscale_oauth_client_id` / `tailscale_oauth_client_secret`
    in the config, or TS_OAUTH_CLIENT_ID / TS_OAUTH_CLIENT_SECRET in the
    environment) from which devopen mints a short-lived, tag:dev, ephemeral key
    for each container. Neither means silence, not a hang.
    """
    cfg = devopen_config.load()
    if (cfg.get("tailscale_authkey") or "").strip():
        return True
    client_id = (os.environ.get("TS_OAUTH_CLIENT_ID")
                 or cfg.get("tailscale_oauth_client_id") or "").strip()
    client_secret = (os.environ.get("TS_OAUTH_CLIENT_SECRET")
                     or cfg.get("tailscale_oauth_client_secret") or "").strip()
    return bool(client_id and client_secret)


def _workspaces_dir(row):
    """The directory devopen should work in. devreap's config is the list's
    source of truth for workspaces_dir (every row came from it), so passing
    anything else could clone beside the directory the UI is showing. The row's
    own path is the last resort: it is `<workspaces_dir>/<name>` by
    construction."""
    cfg = reap_config.load()
    return cfg.get("workspaces_dir") or os.path.dirname(row["path"]) or None
