"""devdash's HTTP surface: a small JSON API, and the built SvelteKit app.

Standard library only. The generated harness was stdlib and four routes do not
justify a framework — and every dependency here is one more thing that has to
be installed before the thing that *stops memory-hungry containers* will run.

Two rules this file exists to enforce:

  * nothing mutating is a GET — a link prefetcher or a phone's back button must
    not be able to stop a container (M2's open/close arrive as POSTs);
  * the server never listens on 0.0.0.0 by default — see config.bind_host.

That second rule *is* the access control. There is no token: the only thing
that can reach this port is a device on the tailnet, and a shared secret in a
URL was one more thing to paste into a phone for no real gain.
"""

import json
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from . import actions, config, jobs, mcp, projects, repos

HEALTH_BODY = b'{"status": "ok"}'

_TRUTHY = ("1", "true", "on", "yes")
_FALSY = ("0", "false", "off", "no")


def _flag(key, body, query, default=False):
    """A boolean request parameter, from the JSON body or the query string.

    Absent means `default` — for `force` that is False, which is the whole
    point: the live-session veto is what happens when nobody said otherwise.
    """
    if key in body:
        value = body[key]
        return value if isinstance(value, bool) else str(value).lower() in _TRUTHY
    if key in query:
        return str(query[key][0]).lower() in _TRUTHY
    return default


def _window_flag(key, body, query, default=None):
    """The `window` parameter: a boolean, or "if_missing" for attach-if-needed.

    Kept apart from `_flag` because that one coerces everything it does not
    recognise to False — which would turn the string mode into "no window".
    Unrecognised input falls back to the default (open), never silently to a
    different meaning.
    """
    if key in body:
        value = body[key]
    elif key in query:
        value = query[key][0]
    else:
        return default
    if value is None or isinstance(value, bool):
        return value
    text = str(value).strip().lower().replace("-", "_")
    if text == "if_missing":
        return "if_missing"
    if text in _TRUTHY:
        return True
    if text in _FALSY:
        return False
    return default


def _run_job(fn, on_log, on_attention, body, query):
    """Run a job's action, then drop the cached samples.

    A `devcontainer up` that has just finished is exactly the moment the list
    the next poll shows becomes wrong, so the caches are cleared on the way out
    — including on failure, where half a container may be up.
    """
    try:
        return fn(
            on_log=on_log,
            on_attention=on_attention,
            fresh=_flag("fresh", body, query, default=None),
            clean=_flag("clean", body, query, default=None),
            # Absent means devopen's default (open a window); false is the
            # headless start (Start); "if_missing" is Open's launch-time check.
            window=_window_flag("window", body, query, default=None),
        )
    finally:
        projects.invalidate()


def web_root(cfg):
    """Where the SvelteKit build landed. Resolved against the repo root, not
    the cwd, because launchd starts the server from /."""
    root = Path(cfg.get("web_dir") or "web/dist")
    if not root.is_absolute():
        root = Path(__file__).resolve().parents[2] / root
    return root


class Handler(SimpleHTTPRequestHandler):
    """JSON API + the built frontend. Reachable only from the tailnet."""

    root = None

    # -- helpers ----------------------------------------------------------

    def _send_json(self, payload, status=200):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    # -- routes -----------------------------------------------------------

    def do_GET(self):
        path = urlparse(self.path).path

        # A cheap liveness answer for any probe. Everything else is as open as
        # this, since the tailnet is what gates access.
        if path == "/healthz":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(HEALTH_BODY)))
            self.end_headers()
            self.wfile.write(HEALTH_BODY)
            return

        # The MCP endpoint is POST-only and streams nothing back, so a GET is
        # refused rather than answered — see mcp.py.
        if path == "/mcp":
            self.send_response(405)
            self.send_header("Allow", "POST")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        try:
            if path == "/api/projects":
                rows, meta = projects.rows(memory=projects.memory(),
                                           connections=projects.connections())
                self._send_json({"projects": rows, **meta})
                return
            if path == "/api/status":
                self._send_json(projects.status())
                return
            if path == "/api/repos":
                available, listing_error = repos.unprovisioned(repos.workspaces_dir())
                self._send_json({"repos": available, "error": listing_error})
                return
            if path.startswith("/api/jobs/"):
                job = jobs.get(path.rsplit("/", 1)[-1])
                if job is None:
                    self._send_json({"error": "no such job"}, status=404)
                else:
                    self._send_json(job)
                return
            if path == "/api/jobs":
                self._send_json({"jobs": jobs.running()})
                return
        except Exception as e:  # noqa: BLE001 — a broken join must not look like a dead server
            self._send_json({"error": f"{type(e).__name__}: {e}"}, status=500)
            return

        self._serve_static()

    def do_POST(self):
        """The only mutating surface, and never a GET: a link prefetcher or a
        phone's back button must not be able to stop a container."""
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/")

        # MCP speaks JSON-RPC on its own terms: the body is a request, not a
        # form, and a body that is not JSON must answer -32700 rather than
        # degrade to {} the way the REST routes do. Handled before _json_body
        # reads (and drains) the request body, for both reasons.
        if path == "/mcp":
            self._handle_mcp()
            return

        parts = [unquote(p) for p in path.split("/") if p]
        body = self._json_body()
        query = parse_qs(parsed.query)

        try:
            # /api/projects/<name>/close — fast (a docker stop and an osascript),
            # so it answers with the outcome rather than a job id.
            if len(parts) == 4 and parts[:2] == ["api", "projects"] and parts[3] == "close":
                result = actions.close_project(parts[2], force=_flag("force", body, query))
                # The container list and the stats sample are cached for the
                # read endpoints; the phone reloads the moment this returns and
                # must not be shown the state it just changed.
                projects.invalidate()
                self._send_json(result)
                return

            # /api/projects/<name>/close-window — close the VS Code window and
            # leave the container running. Fast, like close, so it answers with
            # the outcome rather than a job id.
            if len(parts) == 4 and parts[:2] == ["api", "projects"] and parts[3] == "close-window":
                result = actions.close_window(parts[2])
                projects.invalidate()
                self._send_json(result)
                return

            # /api/projects/<name>/tailscale — register a running container on
            # the tailnet. It waits for the browser login, so like open/provision
            # it answers 202 with a job id; the login URL rides on the job as
            # `attention` for the phone to tap.
            if len(parts) == 4 and parts[:2] == ["api", "projects"] and parts[3] == "tailscale":
                self._start("tailscale", parts[2], body, query,
                            lambda on_log, **kw: actions.register_tailscale(
                                parts[2], on_log=on_log, on_attention=kw.get("on_attention")))
                return

            # /api/projects/<name>/open and /api/provision — potentially minutes
            # of `devcontainer up`, so these answer 202 with a job id and the
            # caller polls /api/jobs/<id> for the log.
            if len(parts) == 4 and parts[:2] == ["api", "projects"] and parts[3] == "open":
                self._start("open", parts[2], body, query,
                            lambda on_log, **kw: actions.open_project(parts[2], on_log=on_log, **kw))
                return

            if parts == ["api", "provision"]:
                repo = str(body.get("repo") or query.get("repo", [""])[0]).strip()
                if not repo:
                    self._send_json({"error": "a repository is required"}, status=400)
                    return
                self._start("provision", repo, body, query,
                            lambda on_log, **kw: actions.provision(repo, on_log=on_log, **kw))
                return
        except actions.ActionError as e:
            self._send_json({"error": str(e)}, status=400)
            return
        except Exception as e:  # noqa: BLE001 — a crashed action is a 500, not a dead server
            self._send_json({"error": f"{type(e).__name__}: {e}"}, status=500)
            return

        self._send_json({"error": "not found"}, status=404)

    def _start(self, kind, target, body, query, fn):
        """Begin a job unless one for the same target is already running.

        The dedupe lives in jobs.start_unique so MCP and this route refuse a
        second job for the same target identically — see jobs.start_unique.
        """
        snapshot, already = jobs.start_unique(kind, target, lambda on_log, on_attention: _run_job(
            fn, on_log, on_attention, body, query))
        if already:
            self._send_json({"error": f"{kind} already running for {target}",
                             "job_id": snapshot["job_id"], "state": snapshot["state"]},
                            status=409)
            return
        self._send_json(snapshot, status=202)

    def _raw_body(self):
        """The request body as text. The MCP route needs the raw bytes to tell
        a parse error from an empty notification; the REST routes want a dict."""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return ""
        if length <= 0:
            return ""
        return self.rfile.read(length).decode("utf-8", "replace")

    def _handle_mcp(self):
        """One JSON-RPC message in, one response out. The endpoint is dark
        until config opts in, because it is a mutating surface an agent drives."""
        cfg = config.load()
        if not (cfg.get("mcp") or {}).get("enabled"):
            self._send_json({"error": "mcp is not enabled"}, status=404)
            return
        raw = self._raw_body()
        try:
            message = json.loads(raw) if raw.strip() else None
        except ValueError:
            # A transport-level fault is -32700, and still an HTTP 200: the
            # JSON-RPC error object is the answer, not an HTTP status.
            self._send_json({"jsonrpc": "2.0", "id": None,
                             "error": {"code": -32700, "message": "parse error"}})
            return
        response = mcp.handle(message, cfg)
        if response is None:
            self.send_response(202)  # a notification: accepted, nothing to say
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self._send_json(response)

    def _json_body(self):
        """The request body as a dict. An unparseable body is {} — every field
        is optional and defaults to the safe side, and a phone is as likely to
        POST nothing as to POST anything."""
        raw = self._raw_body()
        if not raw:
            return {}
        try:
            data = json.loads(raw)
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}

    def end_headers(self):
        """Attach a Cache-Control to every response, decided by URL.

        SvelteKit puts a content hash in each asset name under
        /_app/immutable/, so a URL there is the same bytes for good: cache it
        hard. Everything else — index.html, tile.html, the manifest — keeps its
        name across builds, so it must be revalidated. Without this the phone
        (and the NAS dashboard's iframe) keeps rendering the previous build out
        of its own cache after a deploy, which reads as "the change didn't
        land". `_send_json` sets its own no-store first; respect it rather than
        emitting a second header.
        """
        if not any(b"Cache-Control" in h for h in self._headers_buffer):
            if urlparse(self.path).path.startswith("/_app/immutable/"):
                self.send_header("Cache-Control", "public, max-age=31536000, immutable")
            else:
                self.send_header("Cache-Control", "no-cache")
        super().end_headers()

    def _serve_static(self):
        if self.root is None or not self.root.is_dir():
            body = (
                b"devdash API is up, but the frontend has not been built.\n\n"
                b"  cd web && npm install && npm run build\n\n"
                b"API: /api/projects, /api/status, /healthz\n"
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        super().do_GET()

    def log_message(self, fmt, *args):
        """One line per request on stderr, into the LaunchAgent's log."""


def serve(host, port, root):
    Handler.root = root
    # Fill the memoised samples before the first phone asks for them: `docker
    # stats` alone is ~2s, and paying that while someone watches a spinner is
    # the wrong moment to pay it. Off the request path, so a slow docker only
    # delays the page that arrives during the first seconds after a restart.
    threading.Thread(target=projects.warm, daemon=True, name="warm").start()
    # SimpleHTTPRequestHandler serves relative to its `directory`, NOT the cwd
    # and not Handler.root — without this it happily lists the whole repository
    # (and, under launchd, whatever directory launchd started it in). The class
    # is built by the server as RequestHandlerClass(request, address, server),
    # so the directory is bound with a partial.
    handler = partial(Handler, directory=str(root)) if root is not None else Handler
    # Threading matters: /api/projects shells out to docker per project, and a
    # single-threaded server would freeze the phone on the first poll.
    httpd = ThreadingHTTPServer((host, port), handler)
    httpd.daemon_threads = True
    return httpd
