"""Build the project rows — workspaces × containers × last human build.

This is the join the spec calls the project list. Every primitive comes from
devreap, so the definitions (what counts as a devcontainer, what counts as a
live session, what counts as a human build) have exactly one home.
"""

import datetime as dt
import json
import os
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeout
from contextlib import suppress

from devreap import buildkite, containers, vscode
from devreap import config as reap_config

from . import screen, tailnet

# Reading order for the list: what is up, then what is down but present, then
# what is only a directory. A row's state is the thing the page exists to show,
# so it decides the order.
_STATE_RANK = {"running": 0, "stopped": 1, "absent": 2}

# The last-human-build lookup is one HTTP call per project, and the UI
# refreshes. Six projects on a 5-minute TTL is cheaper than the same six on
# every poll, and a build older than the TTL is not news.
_BUILD_TTL = 300
_build_cache = {}

# How long the page will wait for System Events before answering without it.
#
# On a healthy Mac the two osascript calls take ~0.4s, but System Events is the
# one probe here that can block rather than fail. Run from the LaunchAgent it
# has no Accessibility grant, and macOS answers that by hanging the Apple Event
# instead of refusing it, so `windows.result()` with no timeout held the whole
# /api/projects response open (measured 2026-12-11: 90s and counting, page
# blank). A dashboard must answer; window state is a nicety and the process
# list can answer it instead.
#
# Eight seconds was still too long: measured on mac-studio 2026-12-16, the
# launchd server hit that timeout on *every* /api/projects call (8.1s each),
# because the abandoned osascript hung again as soon as it was retried. So the
# wait is short and a timeout trips a circuit breaker: while it is open the
# process-list probe answers alone, without spawning another osascript at all.
_WINDOW_WAIT_S = 2.0
_WINDOW_COOLDOWN_S = 1800.0
_window_retry_at = 0.0
_window_lock = threading.Lock()

# A ceiling on the other three joins. They are subprocess and HTTPS calls that
# carry their own timeouts, so this only catches the pathological case — but a
# wedged docker exec must not be able to hold the list either.
_PROBE_WAIT_S = 10.0

# The workspaces directory can sit on an external volume (~/DevOpen →
# /Volumes/DataSSD/DevOpen) that stalls: stat answers while listdir/scandir
# hang. Measured on mac-studio 2026-12-17, os.listdir on the mounted path never
# returned, holding /api/projects open with it. The scan is therefore a
# background sample like the docker ones: the list answers without workspace
# directories for a poll rather than waiting on a wedged volume, and picks
# them up when the scan completes.
_WORKSPACE_SCAN_WAIT_S = 2.0


class _Memo:
    """A slow read that answers from a cached value while it refreshes.

    Everything expensive here is a *sample* of a machine that barely changes
    between two polls: `docker stats` alone takes ~2s, and `docker ps` plus an
    inspect per container is another 1.2s. Making the phone wait for a number
    that has not moved since last time is the wrong trade, so after the first
    answer this returns the last one immediately and refreshes behind it —
    stale by at most one TTL, and never blocking.

    Only the first call blocks (there is nothing to serve yet), which is why
    `serve()` warms these at startup. A failed refresh keeps the last good
    value rather than blanking the page; a failure with *no* value yet is
    re-raised, so a broken join still looks like one — but only until the TTL
    expires, after which the next call tries again. A cold failure must not
    poison the memo for the life of the process: the startup warm races the
    docker socket, and a docker that was not up yet has to recover on the next
    poll, not only on a restart.
    """

    def __init__(self, ttl, fn):
        self.ttl = ttl
        self.fn = fn  # a callable, not a bound method: tests monkeypatch these
        self._value = None
        self._at = 0.0
        self._error = None
        self._refreshing = False
        self._cond = threading.Condition()

    def get(self):
        with self._cond:
            if self._value is not None:
                # A value to serve: hand it over now and refresh behind it if
                # it has gone stale.
                if time.monotonic() - self._at > self.ttl and not self._refreshing:
                    self._start()
                return self._value
            # Nothing to serve yet. Try once on the first call, and again on
            # any call after the TTL — a cold failure (docker not up yet at
            # boot, say) must not wedge the memo until a restart. The clock
            # moves on failure too, so this retries on the TTL rather than on
            # every request.
            if not self._refreshing and (
                self._error is None or time.monotonic() - self._at > self.ttl
            ):
                self._start()
            # Wait for the sample rather than hand a caller a half-built
            # answer.
            while self._refreshing:
                self._cond.wait()
            if self._value is None and self._error is not None:
                raise self._error
            return self._value

    def try_get(self, timeout=0.0, default=None):
        """Like `get`, but never waits longer than `timeout` and never raises.

        For a sample that is optional to the page: a cold tailnet or
        live-session probe is several `docker exec`s and can take seconds or
        minutes on a busy container. The first poll should answer with the
        partial list and let the sample fill in behind it, not hold the page
        open until every container has replied. A refresh is started if one is
        needed, and its value reaches the next poll.
        """
        with self._cond:
            if self._value is not None:
                if time.monotonic() - self._at > self.ttl and not self._refreshing:
                    self._start()
                return self._value
            if not self._refreshing and (
                self._error is None or time.monotonic() - self._at > self.ttl
            ):
                self._start()
            deadline = time.monotonic() + timeout
            while self._refreshing:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return default
                self._cond.wait(remaining)
            return self._value if self._value is not None else default

    def _start(self):
        """Call with the condition held."""
        self._refreshing = True
        threading.Thread(target=self._refresh, daemon=True, name="memo").start()

    def _refresh(self):
        try:
            value = self.fn()
        except Exception as e:  # noqa: BLE001 — reported below, never in a thread
            value, self._error = None, e
        else:
            self._error = None
        with self._cond:
            if value is not None:
                self._value = value
            # Move the clock even on failure, so a broken read retries on the
            # TTL rather than on every request.
            self._at = time.monotonic()
            self._refreshing = False
            self._cond.notify_all()

    def clear(self):
        """Forget the value, so the next caller waits for a fresh one. Used
        after an action: the phone reloads the moment a container stops, and it
        must not be shown the state it just changed."""
        with self._cond:
            self._value = None
            self._at = 0.0
            self._error = None


# `docker ps -a` plus four inspects per container is ~1.2s on this machine, and
# both /api/projects and /api/status need the same list, so they share one.
_containers = _Memo(3.0, lambda: containers.list_devcontainers())
# A docker stats sample: ~1.9s, and the numbers move slowly. One poll sees it;
# the next two are free.
_status_sample = _Memo(15.0, lambda: _sample_status())
# One `docker exec` per running container, and the answer barely moves: where a
# container sits on the tailnet changes only when it registers or is rebuilt.
# The same 15s as the stats sample — long enough that a poll is free, short
# enough that a registration the user just completed shows up on the next look.
_tailnet_sample = _Memo(15.0, lambda: _sample_tailnet())
# Three `docker exec`s per running container on every row build is the other
# half of a list load: caching it the same way the stats and tailnet samples
# are cached means a poll answers from the last sample while it refreshes.
_sessions_sample = _Memo(15.0, lambda: _sample_sessions())
# Directory scan of the workspaces root, from the same config the rows use.
_workspace_dirs_sample = _Memo(
    15.0,
    lambda: _workspace_dirs(os.path.expanduser(reap_config.load().get("workspaces_dir") or "")),
)
_MEMOS = (_containers, _status_sample, _tailnet_sample, _sessions_sample, _workspace_dirs_sample)


def warm():
    """Fill the caches off the request path. `serve()` calls this at startup so
    the first phone poll is fast too: a cold cache is a docker sample plus a
    Buildkite call per project, and paying that while someone watches a spinner
    is the wrong moment to pay it.

    The containers list is the one dependency every other read joins against,
    so it goes first; the rest then run at once. Filling them one after another
    made startup take the sum of every probe (containers + stats + tailnet +
    the row join) while the first page waited on whichever memo it hit.
    A docker that is not up yet is a slow page, not a dead server — the next
    request tries again and reports.
    """
    with suppress(Exception):
        _containers.get()
    # Bounded: a sample that wedges (a stalled volume) must not hold startup
    # open; its refresh thread finishes behind the scene and the next poll
    # sees the value.
    calls = [
        (lambda m=m: m.try_get(timeout=_PROBE_WAIT_S))
        for m in (_status_sample, _tailnet_sample, _sessions_sample, _workspace_dirs_sample)
    ]
    calls.append(rows)
    threads = [
        threading.Thread(target=_quiet_call, args=(fn,), daemon=True, name="warm")
        for fn in calls
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()


def _quiet_call(fn):
    with suppress(Exception):
        fn()


def invalidate():
    """Drop the cached samples after something changed on disk or in docker."""
    for memo in _MEMOS:
        memo.clear()


def memory():
    """{container id: bytes} for everything running, from the sampled stats.

    The same sample /api/status shows, so a row's figure and the strip's
    footprint cannot disagree. Stopped containers are absent — they are not in
    `docker stats`, and a stopped container is using nothing. Bounded: a cold
    sample leaves the figures blank for one poll rather than holding the list.
    """
    sample = _status_sample.try_get(timeout=2.0)
    return sample["stats"] if sample else {}


def connections():
    """{container id: tailnet facts} for everything running.

    A running project's reachability — its tailnet state, the ssh target and the
    Blink host — read from the same sample the rows are built from. A failure
    here is not fatal to the page: a missing tailscale is common, and the join
    already degrades every other probe rather than 500ing.
    """
    with suppress(Exception):
        return _tailnet_sample.try_get(timeout=2.0, default={}) or {}
    return {}


def listing():
    """The rows plus the per-row memory and connection samples.

    The two samples are independent joins over separate memos; evaluating them
    left-to-right made a cold /api/projects pay each wait one after the other.
    Start them together so the request waits for the slowest, not the sum.
    """
    # The workspace-directory scan is started here too, not inside `rows()`:
    # on a cold cache each bounded wait costs its full timeout, and paying
    # them one after another doubled the answer time when the volume stalled.
    with ThreadPoolExecutor(max_workers=3) as pool:
        mem = pool.submit(memory)
        conn = pool.submit(connections)
        pool.submit(workspace_dirs)
        return rows(memory=mem.result(), connections=conn.result())


def reset():
    """Test hook: drop every memo between cases."""
    global _window_retry_at
    invalidate()
    _build_cache.clear()
    with _window_lock:
        _window_retry_at = 0.0


def _parse_iso(value):
    """Buildkite timestamps are UTC ISO-8601 with a Z."""
    if not value:
        return None
    try:
        return dt.datetime.strptime(value[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=dt.UTC)
    except ValueError:
        return None


def _age_days(when, now):
    return None if when is None else (now - when).total_seconds() / 86400.0


def _resolved(path):
    """A workspace path reduced to one comparable form.

    `workspaces_dir` is often a symlink (~/DevOpen → /Volumes/DataSSD/DevOpen)
    while a container's label records the real path; realpath is what lets the
    two be compared. An entry that no longer exists still resolves to its own
    lexically-normalised path, so a deleted workspace keeps its identity.
    """
    return os.path.realpath(os.path.expanduser(path)) if path else ""


def _workspace_dirs(workspaces_dir):
    try:
        return sorted(
            e for e in os.listdir(workspaces_dir)
            if not e.startswith(".") and os.path.isdir(os.path.join(workspaces_dir, e))
        )
    except OSError:
        return []


def workspace_dirs():
    """The managed workspace names, from the sampled scan.

    Never blocks for more than `_WORKSPACE_SCAN_WAIT_S`: a cold scan on a
    stalled volume yields no directory-backed projects for this poll, and the
    containers still listed prove the page stays useful.
    """
    with suppress(Exception):
        return _workspace_dirs_sample.try_get(timeout=_WORKSPACE_SCAN_WAIT_S, default=[]) or []
    return []


def workspace_dirs_for(workspaces_dir, timeout=_WORKSPACE_SCAN_WAIT_S):
    """Bounded directory scan for an explicit path (used by the provision
    picker, which may be pointed at a directory other than the configured one).
    """
    result = []

    def scan():
        result.extend(_workspace_dirs(workspaces_dir))

    thread = threading.Thread(target=scan, daemon=True, name="workspace-scan")
    thread.start()
    thread.join(timeout)
    return list(result) if not thread.is_alive() else []


def pipeline_for(name, cfg):
    """The Buildkite pipeline a workspace belongs to (override map, else name)."""
    return (cfg.get("pipeline_map") or {}).get(name, name)


def _last_build(org, slug, token, now):
    """(days, label) for the last human build, cached, never fatal."""
    key = (org, slug)
    hit = _build_cache.get(key)
    if hit and (dt.datetime.now(dt.UTC) - hit[0]).total_seconds() < _BUILD_TTL:
        return hit[1], hit[2]
    days, label = None, None
    if token:
        try:
            last = buildkite.last_human_build(org, slug, token)
        except buildkite.BuildkiteError:
            last = None
        if last:
            days = _age_days(_parse_iso(last["created_at"]), now)
            label = f"#{last['number']} ({last['author']}, {last['branch']})"
    _build_cache[key] = (dt.datetime.now(dt.UTC), days, label)
    return days, label


def rows(now=None, probe_builds=True, memory=None, connections=None):
    """One dict per project: running first, then stopped, then absent, each
    group by name. Read-only: no container is started, stopped or otherwise
    touched.

    The order is the answer to the only question the page is opened to ask —
    what is up, and what is not — so it is decided here rather than left to
    each reader to sort for itself.

    `memory` is {container id: bytes} — the per-container figures from the
    sampled docker stats. The server passes `projects.memory()` so a row carries
    `mem_bytes`; a caller that has not paid for a sample gets None per row
    rather than a hidden two-second read.

    `connections` is {container id: tailnet facts} from `projects.connections()`,
    the same shape of answer: the server passes it so a running row can carry
    how to reach the container (`connection`), and a caller that has not paid
    for the probe gets None rather than a hidden `docker exec` per project.
    """
    global _window_retry_at
    cfg = reap_config.load()
    now = now or dt.datetime.now(dt.UTC)
    token = cfg.get("buildkite_token") or os.environ.get("BUILDKITE_API_TOKEN") or ""
    org = cfg.get("buildkite_org") or "nick-brett"
    workspaces_dir = os.path.expanduser(cfg.get("workspaces_dir") or "")

    devcontainers = _containers.get()

    # Join containers to projects by the resolved workspace *path*, never by
    # basename. Two checkouts can share a basename — a stale ~/devdash beside
    # ~/DevOpen/workspaces/devdash, or a symlinked workspaces_dir beside the
    # real path a container was created from — and a basename join attributes
    # one checkout's container to the other. The page then shows "running" and
    # offers Open Window for a workspace that has no container, devopen builds
    # for its own path, and `devcontainer up` collides on the container name
    # (it names containers after the folder) after the whole image is built.
    by_path = {}
    for c in devcontainers:
        by_path.setdefault(_resolved(c["workspace"]), c)

    # A project is anything we have a workspace directory for, plus anything
    # that has a container — a container whose workspace has been moved or
    # deleted is still holding RAM, so it must not vanish from the list.
    paths = {n: os.path.join(workspaces_dir, n) for n in workspace_dirs()}
    by_name = {name: by_path.get(_resolved(path)) for name, path in paths.items()}
    unmanaged = set()
    managed = {_resolved(p) for p in paths.values()}
    for c in devcontainers:
        if _resolved(c["workspace"]) in managed:
            continue
        # Not one of the managed directories: a second checkout, or a workspace
        # that moved. Name it by its basename when that is free, and by the
        # container's own (unique) name when the basename is already taken —
        # e.g. a stale ~/devdash beside the managed DevOpen/workspaces/devdash.
        name = os.path.basename(c["workspace"].rstrip("/")) or c["name"]
        if name in paths:
            name = c["name"] if c["name"] not in paths else f"{c['name']} [{c['id'][:7]}]"
        paths[name] = c["workspace"]
        by_name[name] = c
        unmanaged.add(name)

    # Four independent waits, run at once rather than one after the other:
    # System Events (two osascript calls, ~0.4s), the live-session probe (three
    # `docker exec`s per running container, ~0.25s each — serial that was the
    # single biggest cost of a poll, and it grows with the number of projects),
    # the per-project Buildkite lookup (one HTTPS call each, ~0.3s, which is
    # what a *cold* first poll spends its seconds on), and the screen-lock
    # probe (~50ms — cheap, but on the request path, so it rides along). The
    # two System Events calls stay in one thread: they share System Events, and
    # serialising them keeps the grant check honest.
    # Every join below is bounded, and the pool is deliberately never joined
    # (no `with`): a thread still stuck in System Events must be abandoned, not
    # waited for, or giving up on it would cost the response anyway.
    pool = ThreadPoolExecutor(max_workers=4)
    with _window_lock:
        probe_windows = time.monotonic() >= _window_retry_at
    windows = pool.submit(_windows, paths) if probe_windows else None
    sessions = pool.submit(_sessions_sample.try_get, 2.0, {})
    lock = pool.submit(screen.locked)
    # Buildkite is only asked about managed workspaces: an unmanaged
    # container's name is not a pipeline, and a lookup named after it would
    # be a wasted call that can only 404.
    builds = pool.submit(
        _last_builds, sorted(n for n in paths if n not in unmanaged),
        org, cfg, token, now,
    ) if probe_builds else None

    windows_answered = True
    if windows is None:
        # The breaker is open: skip the hanging osascript and answer from the
        # process list instead of paying the timeout again.
        windows_answered = False
        open_windows, titles = set(), []
        window_error = "System Events skipped after a timeout; using the process list"
    else:
        try:
            open_windows, window_error, titles = windows.result(timeout=_WINDOW_WAIT_S)
        except FuturesTimeout:
            # Not an error to show as a fault: a Mac that will not answer System
            # Events still has a process list, and that is a real answer. Trip
            # the breaker so the next polls do not each wait the timeout out.
            windows_answered = False
            windows.cancel()
            with _window_lock:
                _window_retry_at = time.monotonic() + _WINDOW_COOLDOWN_S
            open_windows, titles = set(), []
            window_error = f"System Events did not answer within {_WINDOW_WAIT_S:.0f}s"
    lives = _join(sessions, {}, "live sessions")
    screen_locked = _join(lock, False, "screen lock")
    last_builds = _join(builds, {}, "Buildkite") if builds else {}
    pool.shutdown(wait=False, cancel_futures=True)

    # While the screen is locked System Events hides every window, so its empty
    # answer is not evidence of an empty screen — and devopen's launch-time
    # `if_missing` check is the same probe, so trusting it would open a second
    # window. Fall back to the process list, which still answers (see
    # `_process_windows`), and say which source the answer came from. A timed-
    # out System Events is the same case: no answer is not "no windows".
    window_source = "system-events"
    if screen_locked or not windows_answered:
        window_source = "processes"
        open_windows = open_windows | _process_windows(paths)

    out = []
    for name in sorted(paths):
        path = paths[name]
        c = by_name.get(name)
        state = "absent" if not c else ("running" if c["running"] else "stopped")
        live, evidence = lives.get(c["id"], (False, "")) if c else (False, "")
        days, label = last_builds.get(name, (None, None))
        # Only a running container can be reached: a stopped one has no daemon
        # to probe, and its tailnet state is not what the row is about.
        link = connections.get(c["id"]) if (connections and c and state == "running") else None
        out.append({
            "name": name,
            "path": path,
            # A container whose workspace is not one of the managed directories:
            # a second checkout, or a workspace that moved. It is listed because
            # it is holding RAM, but it is not this app's to start or rebuild —
            # the actions refuse it rather than build a colliding container.
            "unmanaged": name in unmanaged,
            "container": c["name"] if c else None,
            "state": state,
            # None for a stopped or absent project: docker stats only counts
            # what is running, and a stopped container is using nothing.
            "mem_bytes": memory.get(c["id"]) if (memory and c) else None,
            "live_session": live,
            "live_evidence": evidence,
            "connection": link,
            "window_open": path in open_windows,
            "pipeline": pipeline_for(name, cfg),
            "last_human_build_days": days,
            "last_build": label,
        })
    # Running, then stopped, then absent — the order the phone wants them in —
    # and by name inside each group, so a row only moves when its container
    # does.
    out.sort(key=lambda r: (_STATE_RANK[r["state"]], r["name"]))
    return out, {
        "window_error": window_error,
        "window_titles": len(titles),
        # While the screen is locked System Events reports every process with
        # zero windows and no error, so the count above cannot be read as fact.
        # Say so, rather than showing a confident "0".
        "screen_locked": screen_locked,
        # Which probe answered `window_open` for the rows: System Events
        # normally, the process list while the screen is locked (the only
        # source that answers then). `window_titles` stays System Events' own
        # count, so a locked screen still reads 0 — this key says why.
        "window_source": window_source,
    }


def _last_builds(names, org, cfg, token, now):
    """{name: (days, label)} — one Buildkite call per project, in parallel.

    A cold cache means one HTTPS call per project: ten of them is the several
    seconds the *first* poll after a restart used to spend, waiting on ten
    round trips one after another. They are independent, so they go at once.
    """
    if not names:
        return {}
    with ThreadPoolExecutor(max_workers=min(8, len(names))) as pool:
        futures = {n: pool.submit(_last_build, org, pipeline_for(n, cfg), token, now)
                   for n in names}
    return {n: f.result() for n, f in futures.items()}


def _join(future, fallback, what):
    """`future`'s value, or `fallback` if it outlives `_PROBE_WAIT_S`.

    A probe that hangs has to degrade to a missing fact, never to a page that
    does not load. `cancel()` only stops a task that has not started, so the
    abandoned thread stays parked — that is the price of answering, and it is
    one thread, not a dead dashboard.
    """
    try:
        return future.result(timeout=_PROBE_WAIT_S)
    except FuturesTimeout:
        future.cancel()
        return fallback


def _windows(paths):
    """(open set, error, titles). One System Events call for the whole list — a
    failure here (no Accessibility grant, no GUI session) must degrade, not
    500 — plus the deliberately separate raw title count that tells "no windows"
    apart from "cannot see windows"."""
    open_windows, window_error = vscode.windows_for(list(paths.values()))
    titles, _ = vscode.list_window_titles()
    return open_windows, window_error, titles


def _process_windows(paths):
    """The workspaces with a VS Code window, read from the process list.

    `paths` is the join's `{name: path}` mapping, and it is `.values()` that is
    read: iterating the mapping itself yields *names*, which the caller's
    `path in open_windows` test can never match — a silent "no window" on a
    locked Mac, which is how this bug shipped once. Taking the mapping (rather
    than a list) is deliberate: a list passed in here now raises instead of
    quietly answering with the wrong kind of value.

    System Events is the only way to *drive* a VS Code window, but it is not
    the only way to *see* one. Opening a window runs

        Code --new-window --folder-uri vscode-remote://dev-container+<hex>…

    and that process *is* the window: the argument survives the screen locking,
    which is exactly when System Events goes blind (AppleScript answers `[]`
    with no error, just as it does when nothing is open).

    That matters because devopen's `if_missing` check reads the same title list:
    on a locked screen both probes agreed there was no window and a second one
    was opened on top of the first. This probe answers where they cannot, and it
    is only consulted while the screen is locked — normally System Events is the
    better source, because it knows window titles.

    A Dev Containers window names its folder inside a hex-encoded JSON
    `hostPath` (devopen's own URI shape); a plain folder window passes
    `--folder-uri file://…` or `--workspace-folder …`. All three are read, and
    the value is matched on the resolved path — `workspaces_dir` is often a
    symlink, and the URI carries whichever spelling the launch used.
    """
    try:
        out = subprocess.run(["ps", "-axo", "command"], capture_output=True,
                             text=True, timeout=10, check=False).stdout
    except (OSError, subprocess.SubprocessError):
        return set()
    wanted = {_resolved(p): p for p in paths.values()}
    found = set()
    for line in out.splitlines():
        path = _folder_arg(line)
        # Hand back the caller's spelling: `window_open` is computed by
        # membership against the row's own path.
        original = wanted.get(_resolved(path))
        if original is not None:
            found.add(original)
    return found


def _folder_arg(line):
    """The workspace folder a VS Code process command line names, or "".

    Only the two arguments that carry a folder are read, so a process that
    merely mentions a project path in some other argument is not mistaken for a
    window on it.
    """
    for flag in ("--folder-uri ", "--workspace-folder "):
        at = line.find(flag)
        if at < 0:
            continue
        value = line[at + len(flag):].split(" ")[0].strip('"').rstrip("/")
        if flag == "--workspace-folder ":
            return value
        return _folder_from_uri(value)
    return ""


def _folder_from_uri(uri):
    """The folder in a VS Code folder URI.

    `vscode-remote://dev-container+<hex-json>/<remote path>` is devopen's own
    shape and the one a container window carries; the hex is the JSON spec
    whose `hostPath` is the folder on this machine. `file://` is a local
    window, where the path is the URI itself.
    """
    prefix = "vscode-remote://dev-container+"
    if uri.startswith(prefix):
        hexpart = ""
        for ch in uri[len(prefix):]:
            if ch not in "0123456789abcdefABCDEF":
                break
            hexpart += ch
        if not hexpart:
            return ""
        try:
            spec = json.loads(bytes.fromhex(hexpart).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return ""
        host_path = spec.get("hostPath") if isinstance(spec, dict) else None
        return host_path.rstrip("/") if isinstance(host_path, str) else ""
    if uri.startswith("file://"):
        return uri[len("file://"):].rstrip("/")
    return ""


def _sample_tailnet():
    """{container id: connection} for every running container, in parallel.

    The probe is one `docker exec` per container, and they are independent, so
    a list of ten costs one exec of wall-clock rather than ten. Anything that
    cannot be reached degrades to "absent" inside `tailnet.connection`.
    """
    devcontainers = _containers.get()
    running = [c for c in devcontainers if c["running"]]
    if not running:
        return {}
    with ThreadPoolExecutor(max_workers=min(8, len(running))) as pool:
        futures = {c["id"]: pool.submit(tailnet.connection, c["id"], c["workspace"])
                   for c in running}
    return {cid: f.result() for cid, f in futures.items()}


def _sample_sessions():
    """{container id: (live, evidence)} for every running container, sampled.

    Same shape as the tailnet sample: the `docker exec`s are paid once per TTL
    and a poll answers from the last one instead of running them again.
    """
    devcontainers = _containers.get()
    running = [c for c in devcontainers if c["running"]]
    return _live_sessions(running)


def _live_sessions(running):
    """{container id: (live, evidence)} for every running container, in
    parallel: `active_session` is three `docker exec`s, and they are
    independent, so the wait is one exec rather than three per project."""
    if not running:
        return {}
    with ThreadPoolExecutor(max_workers=min(8, len(running))) as pool:
        futures = {c["id"]: pool.submit(containers.active_session, c["id"]) for c in running}
    return {cid: f.result() for cid, f in futures.items()}


# --------------------------------------------------------------------------
# Status strip
# --------------------------------------------------------------------------

_UNITS = {
    "B": 1, "kB": 1000, "KiB": 1024, "MB": 10 ** 6, "MiB": 2 ** 20,
    "GB": 10 ** 9, "GiB": 2 ** 30, "TB": 10 ** 12, "TiB": 2 ** 40,
}


def _mem_bytes(text):
    """'1.234GiB' / '512MiB' / '0B' → bytes. Docker mixes SI and IEC units."""
    text = (text or "").strip()
    for unit in ("TiB", "GiB", "MiB", "KiB", "TB", "GB", "MB", "kB", "B"):
        if text.endswith(unit):
            try:
                return float(text[: -len(unit)]) * _UNITS[unit]
            except ValueError:
                return 0.0
    return 0.0


def _docker(args, timeout=30):
    return subprocess.run([containers.DOCKER] + args, capture_output=True, text=True,
                          timeout=timeout, check=False)


def status(devcontainer_ids=None):
    """VM memory, devcontainer counts and the devcontainer footprint — the
    numbers that answer "do I need to close something".

    Both counts are over the *devcontainers*, not every container on the VM.
    `docker stats` sees unrelated containers too (mcp servers, databases, and
    so on), so counting those made "running" exceed the total. How loaded the
    VM is overall is the memory meter's job; these two figures are the ones
    devdash can act on.

    The docker calls come from a memo, so this is a join over two cached
    samples and a count; only a cold cache waits."""
    sample = _status_sample.get()
    stats = sample["stats"]
    if devcontainer_ids is None:
        devcontainer_ids = [c["id"] for c in _containers.get()]
    ids = set(devcontainer_ids)

    return {
        "vm_mem_total": sample["mem_total"],
        "vm_mem_used": sample["used"],
        "container_count": len(devcontainer_ids),
        "running_count": len(ids & stats.keys()),
        "devcontainer_footprint": sum(
            bytes_ for cid, bytes_ in stats.items() if cid in ids
        ),
    }


def _sample_status():
    """The two docker calls that take time: VM memory, and a stats snapshot.

    `docker stats --no-stream` is ~1.9s on its own — it is the floor on this
    endpoint, which is exactly why it is sampled rather than awaited per poll.
    Every failure degrades to a zero rather than a 500: a missing docker must
    not take the page down with it.
    """
    mem_total = None
    try:
        r = _docker(["info", "--format", "{{.MemTotal}}"], timeout=20)
        if r.returncode == 0 and r.stdout.strip().isdigit():
            mem_total = int(r.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        pass

    used = 0.0
    stats = {}
    try:
        r = _docker(["stats", "--no-stream", "--format", "{{.ID}} {{.MemUsage}}"])
        if r.returncode == 0:
            for line in r.stdout.splitlines():
                cid, _, usage = line.strip().partition(" ")
                if not cid:
                    continue
                used += _mem_bytes(usage.split("/")[0])
                stats[cid] = _mem_bytes(usage.split("/")[0])
    except (OSError, subprocess.SubprocessError):
        pass

    return {"mem_total": mem_total, "used": used, "stats": stats}
