"""Open and close — the only mutating code in devdash.

Synthetic names (acme, example-one) throughout: this repo is public, and a
fixture that named a real workspace would publish it. What is being tested is
the *policy* — what devdash refuses, what it passes on, and what it does to the
two halves of Close when only one of them can succeed.
"""

import subprocess

import pytest

from devdash import actions, projects
from devdash import screen as screen_module


def _row(**over):
    row = {
        "name": "acme",
        "path": "/w/acme",
        "container": "acme-dev",
        "state": "running",
        "live_session": False,
        "live_evidence": "",
        "window_open": False,
        "pipeline": "acme",
        "last_human_build_days": None,
        "last_build": None,
    }
    row.update(over)
    return row


@pytest.fixture
def rows(monkeypatch):
    """Patch the join so an action sees exactly one project. Returns a setter
    so a test can reshape the row after setup."""
    state = {"row": _row()}

    def fake_rows(probe_builds=True):
        assert probe_builds is False, "an action must never pay for a Buildkite call"
        return [state["row"]], {"window_error": None, "window_titles": 0}

    monkeypatch.setattr(projects, "rows", fake_rows)
    monkeypatch.setattr(actions.reap_config, "load", lambda: {"workspaces_dir": "/w"})
    # Default: no tailscale authkey configured, so `open` stays silent.
    monkeypatch.setattr(actions.devopen_config, "load", lambda: {"tailscale_authkey": ""})
    # The tailscale gate looks the container up in docker directly; by default a
    # test has no container, so the gate is a no-op and open/provision results
    # are unchanged. A test that wants the gate shapes this list.
    monkeypatch.setattr(actions.containers, "list_devcontainers", list)
    return state


@pytest.fixture
def calls(monkeypatch):
    """Record the container/vscode primitives an action reaches for."""
    log = {"stop": [], "close": []}
    monkeypatch.setattr(actions.containers, "stop",
                        lambda cid, timeout=60: (log["stop"].append(cid) or (True, "acme-dev")))
    monkeypatch.setattr(actions.vscode, "close_workspace_window",
                        lambda ws, process=None: (log["close"].append(ws) or (True, "closed")))
    return log


# -- close ------------------------------------------------------------------


def test_close_refuses_a_live_session_by_default(rows, calls):
    """The veto is the default, and the answer says why — a phone user who is
    told 'live session (tmux: attached)' knows to tap Force, one who is told
    'error' does not."""
    rows["row"] = _row(live_session=True, live_evidence="tmux: attached")
    out = actions.close_project("acme")
    assert out["refused"] is True
    assert out["stopped"] is False
    assert "tmux: attached" in out["detail"]
    assert "force" in out["detail"]
    assert calls["stop"] == [] and calls["close"] == []


def test_close_with_force_stops_a_live_session(rows, calls):
    rows["row"] = _row(live_session=True, live_evidence="tmux: attached")
    out = actions.close_project("acme", force=True)
    assert out.get("refused") is None
    assert out["stopped"] is True
    assert calls["stop"] == ["acme-dev"]


def test_close_stops_a_running_container_and_closes_its_window(rows, calls):
    rows["row"] = _row(state="running", window_open=True)
    out = actions.close_project("acme")
    assert out == {"name": "acme", "stopped": True, "window_closed": True,
                   "container": "acme-dev", "detail": "closed"}
    assert calls["stop"] == ["acme-dev"]
    assert calls["close"] == ["/w/acme"]


def test_close_still_closes_the_window_of_a_stopped_container(rows, calls):
    """The two halves are independent: a container that is already stopped is
    not a failure, and its window is exactly what is still holding RAM."""
    rows["row"] = _row(state="stopped", window_open=True)
    out = actions.close_project("acme")
    assert out["stopped"] is True
    assert out["window_closed"] is True
    assert calls["stop"] == []
    assert calls["close"] == ["/w/acme"]


def test_close_attempts_the_window_even_when_it_looks_closed(rows, calls):
    """window_open is 'System Events can see it now', and System Events answers
    [] while the screen is locked. A false there must not skip the close."""
    rows["row"] = _row(state="running", window_open=False)
    actions.close_project("acme")
    assert calls["close"] == ["/w/acme"]


def test_close_reports_the_window_half_when_it_cannot_close(rows, calls, monkeypatch):
    """A 'save your changes?' sheet keeps the window open. The container is
    stopped either way, so this is a partial success with an honest detail —
    not a failed request that leaves the caller unsure whether RAM came back."""
    monkeypatch.setattr(actions.vscode, "close_workspace_window",
                        lambda ws, process=None: (False, "window still open after close (unsaved changes?)"))
    out = actions.close_project("acme")
    assert out["stopped"] is True
    assert out["window_closed"] is False
    assert "unsaved changes" in out["detail"]


def test_close_of_an_absent_project_touches_nothing(rows, calls):
    rows["row"] = _row(state="absent", container=None)
    out = actions.close_project("acme")
    assert out["stopped"] is False
    assert out["window_closed"] is False
    assert "no container" in out["detail"]
    assert calls["stop"] == [] and calls["close"] == []


# -- close window (container stays up) --------------------------------------


def test_close_window_closes_only_the_window(rows, calls):
    """The container is deliberately left alone: this is the action for a
    window that is in the way, not for reclaiming RAM."""
    rows["row"] = _row(window_open=True)
    out = actions.close_window("acme")
    assert out == {"name": "acme", "window_closed": True,
                   "container": "acme-dev", "detail": "closed"}
    assert calls["stop"] == []
    assert calls["close"] == ["/w/acme"]


def test_close_window_is_not_vetoed_by_a_live_session(rows, calls):
    """A live session lives in the container, and the container survives, so
    the veto that guards close_project does not apply here."""
    rows["row"] = _row(live_session=True, live_evidence="tmux: attached")
    out = actions.close_window("acme")
    assert out.get("refused") is None
    assert out["window_closed"] is True
    assert calls["stop"] == [] and calls["close"] == ["/w/acme"]


def test_close_window_does_not_stop_a_stopped_container(rows, calls):
    rows["row"] = _row(state="stopped", window_open=True)
    out = actions.close_window("acme")
    assert out["window_closed"] is True
    assert calls["stop"] == []


def test_close_window_of_an_absent_project_still_closes_the_stale_window(rows, calls):
    """No container is not a reason to refuse the window half. A window can
    outlive its container (reaped, or the container deleted while the window
    stayed), and the page offers Close Window whenever it can see one — so an
    absent project must dismiss it rather than answer "no container to leave
    running" without trying."""
    rows["row"] = _row(state="absent", container=None, window_open=True)
    out = actions.close_window("acme")
    assert out == {"name": "acme", "window_closed": True,
                   "container": None, "detail": "closed"}
    assert calls["stop"] == []
    assert calls["close"] == ["/w/acme"]


# -- open -------------------------------------------------------------------


def test_open_reuses_devopen_with_the_safe_defaults(rows, monkeypatch):
    seen = {}

    def fake_open(repo_url, **kw):
        seen["repo_url"] = repo_url
        seen.update(kw)
        return "vscode-remote://dev-container+abc/acme"

    monkeypatch.setattr(actions.opener, "open_repo", fake_open)
    out = actions.open_project("acme")
    assert out["uri"].startswith("vscode-remote://")
    assert seen["repo_url"] == "acme"
    assert seen["workspaces_dir"] == "/w"
    # A server cannot answer a prompt, so tailscale must never be None ("ask").
    assert seen["tailscale"] is False
    assert seen["fresh"] is False and seen["clean"] is False


def test_open_registers_tailscale_when_there_is_a_key(rows, monkeypatch):
    """Registering is most of the point of opening from a phone — ssh, a
    terminal app or VS Code over the tailnet all need a MagicDNS name. Without
    a key, `tailscale up` wants a browser and the server cannot help, so it
    stays silent rather than hanging."""
    seen = {}
    monkeypatch.setattr(actions.opener, "open_repo",
                        lambda repo_url, **kw: seen.update(kw) or "uri")
    monkeypatch.setattr(actions.devopen_config, "load", lambda: {"tailscale_authkey": "tskey-x"})
    actions.open_project("acme")
    assert seen["tailscale"] is True

    monkeypatch.setattr(actions.devopen_config, "load", lambda: {"tailscale_authkey": "  "})
    actions.open_project("acme")
    assert seen["tailscale"] is False


def test_open_registers_tailscale_with_an_oauth_client(rows, monkeypatch):
    """The key need not be static: with an OAuth client configured, devopen
    mints a short-lived tag:dev ephemeral key per container. devdash must still
    ask for registration or the container never reaches the tailnet."""
    seen = {}
    monkeypatch.setattr(actions.opener, "open_repo",
                        lambda repo_url, **kw: seen.update(kw) or "uri")
    monkeypatch.delenv("TS_OAUTH_CLIENT_ID", raising=False)
    monkeypatch.delenv("TS_OAUTH_CLIENT_SECRET", raising=False)
    monkeypatch.setattr(actions.devopen_config, "load", lambda: {
        "tailscale_authkey": "",
        "tailscale_oauth_client_id": "cid",
        "tailscale_oauth_client_secret": "csec",
    })
    actions.open_project("acme")
    assert seen["tailscale"] is True

    # Half a client is not a client.
    monkeypatch.setattr(actions.devopen_config, "load", lambda: {
        "tailscale_authkey": "",
        "tailscale_oauth_client_id": "cid",
        "tailscale_oauth_client_secret": "",
    })
    actions.open_project("acme")
    assert seen["tailscale"] is False

    # Environment credentials work too, as they do for devopen itself.
    monkeypatch.setenv("TS_OAUTH_CLIENT_ID", "cid")
    monkeypatch.setenv("TS_OAUTH_CLIENT_SECRET", "csec")
    actions.open_project("acme")
    assert seen["tailscale"] is True


def test_open_threads_fresh_and_clean_through(rows, monkeypatch):
    seen = {}
    monkeypatch.setattr(actions.opener, "open_repo",
                        lambda repo_url, **kw: seen.update(kw) or "uri")
    actions.open_project("acme", fresh=True, clean=True)
    assert seen["fresh"] is True and seen["clean"] is True


def test_start_passes_open_window_false_and_reports_container_only(rows, monkeypatch):
    """Start is Open without the window. devdash must not fake it by opening
    and then closing a window — devopen takes the decision, and the result says
    there is no URI so nothing claims one."""
    seen = {}
    monkeypatch.setattr(actions.opener, "open_repo",
                        lambda repo_url, **kw: seen.update(kw) or None)
    out = actions.open_project("acme", window=False)
    assert seen["open_window"] is False
    assert out["uri"] is None
    assert out["started_only"] is True


def test_open_can_ask_for_a_window_only_if_missing(rows, monkeypatch):
    """The third window mode is a string, and it must reach devopen verbatim —
    `bool("if_missing")` is True, which would silently turn it back into an
    unconditional open."""
    seen = {}
    monkeypatch.setattr(actions.opener, "open_repo",
                        lambda repo_url, **kw: seen.update(kw) or "uri")
    out = actions.open_project("acme", window="if_missing")
    assert seen["open_window"] == "if_missing"
    assert "started_only" not in out


def test_an_unknown_window_mode_is_an_action_error(rows):
    with pytest.raises(actions.ActionError) as excinfo:
        actions.open_project("acme", window="sometimes")
    assert "if_missing" in str(excinfo.value)


def test_open_leaves_devopens_window_default_alone(rows, monkeypatch):
    """When no caller asks, open_window is not in the call at all — the default
    is devopen's to hold, not devdash's to restate."""
    seen = {}
    monkeypatch.setattr(actions.opener, "open_repo",
                        lambda repo_url, **kw: seen.update(kw) or "uri")
    actions.open_project("acme")
    assert "open_window" not in seen
    assert "started_only" not in actions.open_project("acme")


def test_open_collects_the_log_instead_of_printing_it(rows, monkeypatch):
    """Under launchd there is no terminal; the tail of devopen's output is the
    only thing that can explain a slow or failed open to the phone."""
    def fake_open(repo_url, on_log, **kw):
        on_log("Cloning acme → /w/acme")
        on_log("Container ready: abc123")
        return "uri"

    monkeypatch.setattr(actions.opener, "open_repo", fake_open)
    out = actions.open_project("acme")
    assert out["log"] == ["Cloning acme → /w/acme", "Container ready: abc123"]


def test_open_turns_a_devopen_failure_into_an_action_error(rows, monkeypatch):
    def boom(repo_url, **kw):
        raise actions.opener.DevopenError("command failed (128): git clone")

    monkeypatch.setattr(actions.opener, "open_repo", boom)
    with pytest.raises(actions.ActionError) as excinfo:
        actions.open_project("acme")
    assert "git clone" in str(excinfo.value)


def test_open_refuses_a_container_from_an_unmanaged_workspace(rows, monkeypatch):
    """An unmanaged row is a container whose path is not in workspaces_dir.
    Starting it would build a *new* container at the managed path and leave the
    real one untouched, so the answer is a refusal that says which two things
    are being confused."""
    rows["row"] = _row(name="acme-devcontainer", path="/stale/acme",
                       unmanaged=True)
    called = []
    monkeypatch.setattr(actions.opener, "open_repo",
                        lambda repo_url, **kw: called.append(repo_url) or "uri")
    with pytest.raises(actions.ActionError) as excinfo:
        actions.open_project("acme-devcontainer")
    message = str(excinfo.value)
    assert "/stale/acme" in message
    assert "not in the workspaces directory" in message
    assert called == []


def test_open_refuses_when_another_checkout_owns_the_container_name(rows, monkeypatch):
    """The devcontainer CLI names containers after the folder and devopen passes
    --remove-existing-container, so building here would delete the other
    checkout's container. Refuse before the build, naming both paths."""
    rows["row"] = _row(state="absent", container=None)
    monkeypatch.setattr(actions.containers, "list_devcontainers", lambda: [{
        "id": "c1", "name": "acme-dev", "workspace": "/stale/acme", "running": True,
    }])
    called = []
    monkeypatch.setattr(actions.opener, "open_repo",
                        lambda repo_url, **kw: called.append(repo_url) or "uri")
    with pytest.raises(actions.ActionError) as excinfo:
        actions.open_project("acme")
    message = str(excinfo.value)
    assert "/stale/acme" in message and "/w/acme" in message
    assert "acme-dev" in message
    assert called == []


def test_open_proceeds_when_the_same_path_already_has_the_container(rows, monkeypatch):
    """The guard is about a *different* path. The row's own container must not
    trip it — that is the ordinary reuse path."""
    rows["row"] = _row(state="absent", container=None)
    monkeypatch.setattr(actions.containers, "list_devcontainers", lambda: [{
        "id": "c1", "name": "acme-dev", "workspace": "/w/acme", "running": False,
    }])
    monkeypatch.setattr(actions.opener, "open_repo", lambda repo_url, **kw: "uri")
    assert actions.open_project("acme")["uri"] == "uri"


def test_open_refuses_a_second_window_when_the_screen_is_locked(rows, monkeypatch):
    """devopen's `if_missing` check is System Events too, so on a locked screen
    it cannot see the window the page already inferred from the process list —
    it would open a second one. Stop here instead, before the job is created."""
    rows["row"] = _row(state="running", window_open=True)
    monkeypatch.setattr(screen_module, "locked", lambda: True)
    called = []
    monkeypatch.setattr(actions.opener, "open_repo",
                        lambda repo_url, **kw: called.append(repo_url) or "uri")
    with pytest.raises(actions.ActionError) as excinfo:
        actions.open_project("acme", window="if_missing")
    assert "already open" in str(excinfo.value)
    assert "locked" in str(excinfo.value)
    assert called == []


def test_open_still_opens_a_window_when_the_screen_is_locked_but_none_is_open(rows, monkeypatch):
    """The guard is about a window that exists. A locked Mac with no window is
    the ordinary phone case — that is the whole reason Open exists."""
    rows["row"] = _row(state="running", window_open=False)
    monkeypatch.setattr(screen_module, "locked", lambda: True)
    monkeypatch.setattr(actions.opener, "open_repo", lambda repo_url, **kw: "uri")
    assert actions.open_project("acme", window="if_missing")["uri"] == "uri"


def test_open_trusts_devopen_when_the_screen_is_unlocked(rows, monkeypatch):
    """Unlocked, System Events and devopen agree, and a stale `window_open` is
    exactly what `if_missing` is there to absorb — so the request goes through."""
    rows["row"] = _row(state="running", window_open=True)
    monkeypatch.setattr(screen_module, "locked", lambda: False)
    monkeypatch.setattr(actions.opener, "open_repo", lambda repo_url, **kw: "uri")
    assert actions.open_project("acme", window="if_missing")["uri"] == "uri"



# -- tailscale registration --------------------------------------------------


def test_register_tailscale_registers_waits_and_starts_the_agent(rows, monkeypatch):
    """The manual retry now stands still for the login and re-runs the hook, so
    it also fixes a container that was already on the tailnet but whose agent
    never came up."""
    monkeypatch.setattr(actions.containers, "list_devcontainers", lambda: [_container()])
    monkeypatch.setattr(actions.tailnet, "facts",
                        lambda cid: {"state": "logged_out", "ip": None})
    monkeypatch.setattr(actions.tailnet, "register",
                        lambda cid, host: {"started": True, "url": "https://login.tailscale.com/a/x",
                                           "detail": "authenticate"})
    monkeypatch.setattr(actions.tailnet, "wait_connected", lambda cid, timeout, **kw: True)
    monkeypatch.setattr(actions, "start_agent", lambda cid, ws, log=None: (True, "ok"))
    out = actions.register_tailscale("acme")
    assert out["name"] == "acme" and out["started"] is True
    assert out["state"] == "connected" and out["agent_started"] is True
    assert out["url"].startswith("https://login.tailscale.com/")


def test_register_tailscale_refuses_a_container_that_is_not_running(rows):
    rows["row"] = _row(state="stopped")
    with pytest.raises(actions.ActionError) as excinfo:
        actions.register_tailscale("acme")
    assert "not running" in str(excinfo.value)


# -- the tailscale gate that open/provision run ------------------------------
#
# This is the step the CLI takes mid-open and devdash used to skip without an
# authkey. It must stop the job, hand the phone the login URL, wait, and only
# then re-run the post-start hook so the container agent starts with an address.


def _container(**over):
    c = {"id": "acme-dev", "name": "acme-dev", "workspace": "/w/acme", "running": True}
    c.update(over)
    return c


def test_gate_is_a_noop_without_a_container(rows):
    assert actions.tailscale_gate("acme", lambda line: None) is None


def test_gate_is_a_noop_when_already_connected(rows, monkeypatch):
    monkeypatch.setattr(actions.containers, "list_devcontainers", lambda: [_container()])
    monkeypatch.setattr(actions.tailnet, "facts",
                        lambda cid: {"state": "connected", "ip": "100.0.0.1"})
    assert actions.tailscale_gate("acme", lambda line: None) is None


def test_gate_speaks_when_tailscale_is_not_up_yet(rows, monkeypatch):
    """The bug this fixes: a first launch whose tailscaled has not come up yet
    returned None with no message, so the phone saw an ordinary build log and no
    hint that registering was even possible. Now it logs and sets attention,
    pointing at the tile's Register button."""
    monkeypatch.setattr(actions.containers, "list_devcontainers", lambda: [_container()])
    monkeypatch.setattr(actions.tailnet, "facts",
                        lambda cid: {"state": "absent", "ip": None})
    monkeypatch.setattr(actions.tailnet, "present", lambda cid: True)
    monkeypatch.setattr(actions.tailnet, "ensure_daemon",
                        lambda cid, timeout=15.0: "absent")
    seen = {}
    out = actions.tailscale_gate(
        "acme",
        lambda line: seen.setdefault("log", []).append(line),
        lambda payload: seen.update(attention=payload),
    )
    assert out is not None
    assert out["state"] == "absent" and out["url"] is None
    assert any("tailscale" in line for line in seen["log"])
    # It must try to *start* the daemon, not just wait for one nobody started.
    assert any("starting tailscaled" in line for line in seen["log"])
    assert seen["attention"]["kind"] == "tailscale"
    assert seen["attention"]["url"] is None
    assert "Register" in seen["attention"]["detail"]


def test_gate_speaks_when_register_returns_no_login_url(rows, monkeypatch):
    """A `register` that comes back without a URL used to leave the job looking
    like a plain "logged out" with nothing to tap. It must log and set attention
    so the phone still has a way forward."""
    monkeypatch.setattr(actions.containers, "list_devcontainers", lambda: [_container()])
    monkeypatch.setattr(actions.tailnet, "facts",
                        lambda cid: {"state": "logged_out", "ip": None})
    monkeypatch.setattr(actions.tailnet, "register",
                        lambda cid, host: {"started": True, "url": None,
                                           "detail": "no login URL yet"})
    seen = {}
    out = actions.tailscale_gate(
        "acme",
        lambda line: seen.setdefault("log", []).append(line),
        lambda payload: seen.update(attention=payload),
    )
    assert out["url"] is None
    assert seen["attention"]["url"] is None
    assert any("tailscale" in line for line in seen["log"])


def test_gate_restarts_the_post_start_hook_when_it_had_to_start_the_daemon(rows, monkeypatch):
    """A daemon nobody started means postStartCommand never ran (a plain
    `docker start` skips it), so the hook's other jobs — sshd, socat, the agent
    — are missing too. Once the node reconnects from its persisted state, the
    hook must be re-run rather than returning None as if all was well."""
    monkeypatch.setattr(actions.containers, "list_devcontainers", lambda: [_container()])
    monkeypatch.setattr(actions.tailnet, "facts",
                        lambda cid: {"state": "absent", "ip": None})
    monkeypatch.setattr(actions.tailnet, "present", lambda cid: True)
    monkeypatch.setattr(actions.tailnet, "ensure_daemon",
                        lambda cid, timeout=15.0: "connected")
    seen = {}
    monkeypatch.setattr(actions, "start_agent",
                        lambda cid, ws, log=None: (seen.update(agent=ws) or True, "hook re-ran"))
    out = actions.tailscale_gate(
        "acme", lambda line: seen.setdefault("log", []).append(line),
        lambda payload: seen.update(attention=payload))
    assert out["connected"] is True and out["agent_started"] is True
    assert seen["agent"] == "/w/acme"
    assert any("starting tailscaled" in line for line in seen["log"])


def test_gate_waits_for_a_starting_daemon_then_registers(rows, monkeypatch):
    """`absent` while tailscaled starts is not a dead end: wait, then take the
    login URL exactly as for any other logged-out node."""
    monkeypatch.setattr(actions.containers, "list_devcontainers", lambda: [_container()])
    monkeypatch.setattr(actions.tailnet, "facts",
                        lambda cid: {"state": "absent", "ip": None})
    monkeypatch.setattr(actions.tailnet, "present", lambda cid: True)
    monkeypatch.setattr(actions.tailnet, "ensure_daemon",
                        lambda cid, timeout=15.0: "logged_out")
    monkeypatch.setattr(actions.tailnet, "register",
                        lambda cid, host: {"started": True,
                                           "url": "https://login.tailscale.com/a/x",
                                           "detail": "authenticate to finish"})
    monkeypatch.setattr(actions.tailnet, "wait_connected",
                        lambda cid, timeout, on_wait=None: True)
    monkeypatch.setattr(actions, "start_agent", lambda cid, ws, log=None: (True, "agent started"))
    seen = {}
    out = actions.tailscale_gate(
        "acme", lambda line: seen.setdefault("log", []).append(line),
        lambda payload: seen.update(attention=payload))
    assert out["state"] == "connected" and out["url"] == "https://login.tailscale.com/a/x"
    assert seen["attention"]["url"] == "https://login.tailscale.com/a/x"


def test_gate_treats_a_silent_register_that_connected_as_success(rows, monkeypatch):
    """A node that reconnects on its own gives `register` no URL to hand out.
    That is a success, not a failed login — ask the container before saying so."""
    monkeypatch.setattr(actions.containers, "list_devcontainers", lambda: [_container()])
    states = iter(["logged_out", "connected"])
    monkeypatch.setattr(actions.tailnet, "facts",
                        lambda cid: {"state": next(states, "connected"), "ip": "100.0.0.1"})
    monkeypatch.setattr(actions.tailnet, "register",
                        lambda cid, host: {"started": False, "url": None,
                                           "detail": "acme reconnected to the tailnet"})
    monkeypatch.setattr(actions, "start_agent", lambda cid, ws, log=None: (True, "agent started"))
    out = actions.tailscale_gate("acme", lambda line: None)
    assert out["state"] == "connected" and out["connected"] is True
    assert out["url"] is None and out["agent_started"] is True


def test_register_tailscale_reports_when_tailscale_is_not_up(rows, monkeypatch):
    """The manual Register tap must not claim success when the gate could not
    start anything because tailscale has no state yet."""
    monkeypatch.setattr(actions.containers, "list_devcontainers", lambda: [_container()])
    monkeypatch.setattr(actions.tailnet, "facts",
                        lambda cid: {"state": "absent", "ip": None})
    monkeypatch.setattr(actions.tailnet, "present", lambda cid: True)
    monkeypatch.setattr(actions.tailnet, "wait_for_tailscale",
                        lambda cid, timeout=15.0, interval=1.5: "absent")
    out = actions.register_tailscale("acme")
    assert out["started"] is False and out["state"] == "absent"


def test_gate_registers_waits_then_starts_the_agent(rows, monkeypatch):
    monkeypatch.setattr(actions.containers, "list_devcontainers", lambda: [_container()])
    monkeypatch.setattr(actions.tailnet, "facts",
                        lambda cid: {"state": "logged_out", "ip": None})
    monkeypatch.setattr(actions.tailnet, "register",
                        lambda cid, host: {"started": True, "detail": "authenticate",
                                           "url": "https://login.tailscale.com/a/x"})
    monkeypatch.setattr(actions.tailnet, "wait_connected", lambda cid, timeout, **kw: True)
    started = {}
    monkeypatch.setattr(actions, "start_agent",
                        lambda cid, ws, log=None: started.update(cid=cid, ws=ws) or (True, "ok"))
    seen = {}
    out = actions.tailscale_gate(
        "acme",
        lambda line: seen.setdefault("log", []).append(line),
        lambda payload: seen.update(attention=payload),
    )
    assert out["state"] == "connected"
    assert out["connected"] is True and out["agent_started"] is True
    assert started == {"cid": "acme-dev", "ws": "/w/acme"}
    # The URL reaches the caller as structured state, not only as a log line, so
    # the phone can render a tap target.
    assert seen["attention"]["kind"] == "tailscale"
    assert seen["attention"]["url"].startswith("https://login.tailscale.com/")
    assert any("login.tailscale.com" in line for line in seen["log"])


def test_gate_reports_a_timeout_without_touching_the_agent(rows, monkeypatch):
    monkeypatch.setattr(actions.containers, "list_devcontainers", lambda: [_container()])
    monkeypatch.setattr(actions.tailnet, "facts",
                        lambda cid: {"state": "logged_out", "ip": None})
    monkeypatch.setattr(actions.tailnet, "register",
                        lambda cid, host: {"started": True, "detail": "authenticate",
                                           "url": "https://login.tailscale.com/a/x"})
    monkeypatch.setattr(actions.tailnet, "wait_connected", lambda cid, timeout, **kw: False)

    def must_not_start(*a, **kw):
        raise AssertionError("the agent must not start before the container is on the tailnet")

    monkeypatch.setattr(actions, "start_agent", must_not_start)
    out = actions.tailscale_gate("acme", lambda line: None)
    assert out["state"] == "logged_out"
    assert out["connected"] is False and "agent_started" not in out


def test_open_project_carries_the_tailscale_result(rows, monkeypatch):
    monkeypatch.setattr(actions.opener, "open_repo", lambda repo_url, **kw: "uri")
    monkeypatch.setattr(actions, "tailscale_gate",
                        lambda name, on_log, on_attention=None:
                        {"state": "logged_out", "url": "https://login.tailscale.com/a/x"})
    out = actions.open_project("acme")
    assert out["tailscale"]["url"].startswith("https://login.tailscale.com/")


def test_provision_carries_the_tailscale_result(rows, monkeypatch):
    monkeypatch.setattr(actions.opener, "open_repo", lambda repo_url, **kw: "uri")
    monkeypatch.setattr(actions, "tailscale_gate",
                        lambda name, on_log, on_attention=None: {"state": "connected"})
    out = actions.provision("acme", on_log=lambda line: None)
    assert out["tailscale"] == {"state": "connected"}


class _fake_proc:
    """A Popen stand-in: the hook's output lines, then its exit code."""

    def __init__(self, lines=(), code=0):
        self.stdout = iter(line + "\n" for line in lines)
        self._code = code
        self.killed = False

    def wait(self):
        return self._code

    def kill(self):
        self.killed = True


def test_start_agent_reruns_the_hook_as_the_container_user(monkeypatch, tmp_path):
    """The hook must run as the container's own user with the right HOME — this
    repo's is `node`, and `docker exec -u vscode` would simply fail. With no
    `remoteUser` in the config, the container's own `Config.User` is the source."""
    ws = tmp_path / "acme"
    (ws / ".devcontainer").mkdir(parents=True)
    (ws / ".devcontainer" / "devcontainer.json").write_text(
        '{"workspaceFolder": "/workspaces/acme", '
        '"postStartCommand": "bash /workspaces/acme/.devcontainer/post-start-setup.sh"}')
    calls = []

    def fake_run(argv, **kw):
        calls.append(argv)
        if "inspect" in argv:
            return subprocess.CompletedProcess(argv, 0, "node\n", "")
        if argv[2:4] == ["-u", "root"] and "getent passwd" in argv[-1]:
            return subprocess.CompletedProcess(argv, 0, "/home/node\n", "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(actions.subprocess, "run", fake_run)
    popen_calls = []

    def fake_popen(argv, **kw):
        popen_calls.append(argv)
        return _fake_proc()

    monkeypatch.setattr(actions.subprocess, "Popen", fake_popen)
    ok, detail = actions.start_agent("acme-dev", str(ws))
    assert ok is True and "post-start" in detail
    hook = popen_calls[-1]
    assert hook[2:4] == ["-u", "node"]
    assert "HOME=/home/node" in hook
    assert hook[hook.index("-w") + 1] == "/workspaces/acme"
    assert hook[-3:] == ["sh", "-lc",
                         "bash /workspaces/acme/.devcontainer/post-start-setup.sh"]


def test_container_user_falls_back_to_the_workspace_owner(monkeypatch, tmp_path):
    """When the container's config names no user, the workspace owner is the last
    guess (`stat`). A root-owned workspace here means root, not a crash."""
    ws = tmp_path / "acme"
    calls = []

    def fake_run(argv, **kw):
        calls.append(argv)
        if "inspect" in argv:
            return subprocess.CompletedProcess(argv, 0, "\n", "")
        if "stat -c %U" in argv[-1]:
            return subprocess.CompletedProcess(argv, 0, "vscode\n", "")
        if "getent passwd" in argv[-1]:
            return subprocess.CompletedProcess(argv, 0, "/home/vscode\n", "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(actions.subprocess, "run", fake_run)
    assert actions._container_user("acme-dev", {"workspaceFolder": "/workspaces/acme"}, str(ws)) == (
        "vscode",
        "/home/vscode",
    )


def test_container_user_prefers_remote_user_over_the_container(monkeypatch, tmp_path):
    """An explicit `remoteUser` in the config wins; we do not even inspect."""
    calls = []

    def fake_run(argv, **kw):
        calls.append(argv)
        assert "inspect" not in argv
        return subprocess.CompletedProcess(argv, 0, "/home/node\n", "")

    monkeypatch.setattr(actions.subprocess, "run", fake_run)
    assert actions._container_user("acme-dev", {"remoteUser": "node"}, str(tmp_path / "acme")) == (
        "node",
        "/home/node",
    )


def test_start_agent_reports_a_failed_hook(monkeypatch, tmp_path):
    ws = tmp_path / "acme"
    (ws / ".devcontainer").mkdir(parents=True)
    (ws / ".devcontainer" / "devcontainer.json").write_text('{"postStartCommand": "boom"}')
    monkeypatch.setattr(actions.subprocess, "run",
                        lambda argv, **kw: subprocess.CompletedProcess(argv, 0, "", ""))
    monkeypatch.setattr(actions.subprocess, "Popen",
                        lambda argv, **kw: _fake_proc(["starting", "agent: no address"], 3))
    ok, detail = actions.start_agent("acme-dev", str(ws))
    assert ok is False
    assert "exited 3" in detail and "no address" in detail


def test_start_agent_streams_the_hook_output(monkeypatch, tmp_path):
    """A hook that installs things can take minutes; the job log must show its
    lines as they arrive, not only a summary at the end."""
    ws = tmp_path / "acme"
    (ws / ".devcontainer").mkdir(parents=True)
    (ws / ".devcontainer" / "devcontainer.json").write_text(
        '{"remoteUser": "node", "postStartCommand": "bash /w/hook.sh"}')
    monkeypatch.setattr(actions.subprocess, "run",
                        lambda argv, **kw: subprocess.CompletedProcess(argv, 0, "/home/node\n", ""))
    monkeypatch.setattr(actions.subprocess, "Popen",
                        lambda argv, **kw: _fake_proc(["sshd: started", "agent: up"], 0))
    logs = []
    ok, _ = actions.start_agent("acme-dev", str(ws), on_log=logs.append)
    assert ok is True
    assert logs == ["[hook] sshd: started", "[hook] agent: up"]


def test_start_agent_without_a_hook_is_reported_not_guessed(tmp_path):
    (tmp_path / ".devcontainer").mkdir()
    (tmp_path / ".devcontainer" / "devcontainer.json").write_text("{}")
    ok, detail = actions.start_agent("acme-dev", str(tmp_path))
    assert ok is False and "no postStartCommand" in detail


def test_post_start_command_reads_a_string_and_an_array(tmp_path):
    config = tmp_path / ".devcontainer"
    config.mkdir()
    (config / "devcontainer.json").write_text('{"postStartCommand": "echo hi"}')
    assert actions._post_start_command(actions._devcontainer_config(str(tmp_path))) == ["sh", "-lc", "echo hi"]

    (config / "devcontainer.json").write_text('{"postStartCommand": ["echo", "hi"]}')
    assert actions._post_start_command(actions._devcontainer_config(str(tmp_path))) == ["echo", "hi"]

    (config / "devcontainer.json").write_text("{}")
    assert actions._post_start_command(actions._devcontainer_config(str(tmp_path))) is None
    assert actions._post_start_command(actions._devcontainer_config("/nonexistent")) is None


# -- provision ---------------------------------------------------------------


def test_provision_expands_a_repo_and_reports_the_project_name(rows, monkeypatch):
    """`owner/name` becomes a URL, and the workspace directory devopen will
    create is the repo's basename — that is the name the project list will
    show once this finishes, so it is the name worth returning."""
    seen = {}
    monkeypatch.setattr(actions.opener, "open_repo",
                        lambda repo_url, **kw: seen.update(repo_url=repo_url, **kw) or "uri")
    out = actions.provision("nickbrett1/acme", on_log=lambda line: None)
    assert seen["repo_url"] == "https://github.com/nickbrett1/acme.git"
    assert seen["workspaces_dir"] == "/w"
    assert out == {"name": "acme", "repo": "https://github.com/nickbrett1/acme.git", "uri": "uri"}


def test_provision_passes_a_url_through_unchanged(rows, monkeypatch):
    seen = {}
    monkeypatch.setattr(actions.opener, "open_repo",
                        lambda repo_url, **kw: seen.update(repo_url=repo_url) or "uri")
    actions.provision("git@github.com:nickbrett1/acme.git", on_log=lambda line: None)
    assert seen["repo_url"] == "git@github.com:nickbrett1/acme.git"


def test_provision_streams_to_the_given_log(rows, monkeypatch):
    def fake_open(repo_url, on_log, **kw):
        on_log("Cloning…")
        return "uri"

    monkeypatch.setattr(actions.opener, "open_repo", fake_open)
    lines = []
    actions.provision("acme", on_log=lines.append)
    assert lines == ["Cloning…"]


def test_provision_without_a_repository_is_an_action_error(rows):
    for empty in ("", "   ", None):
        with pytest.raises(actions.ActionError):
            actions.provision(empty, on_log=lambda line: None)


# -- the devcontainer-config preflight --------------------------------------


def test_open_refuses_a_workspace_with_no_devcontainer_config(
        tmp_path, rows, monkeypatch):
    """A repo that is not devcontainer-ready makes `devcontainer up` exit 1
    with nothing but that code. Catch it before devopen starts a build, and
    say which file is missing and where."""
    (tmp_path / "acme").mkdir()
    monkeypatch.setattr(actions.reap_config, "load",
                        lambda: {"workspaces_dir": str(tmp_path)})
    called = []
    monkeypatch.setattr(actions.opener, "open_repo",
                        lambda repo_url, **kw: called.append(repo_url) or "uri")
    with pytest.raises(actions.ActionError) as excinfo:
        actions.open_project("acme")
    message = str(excinfo.value)
    assert "acme" in message
    assert "no devcontainer config" in message
    assert ".devcontainer/devcontainer.json" in message
    assert str(tmp_path / "acme") in message
    assert called == []


@pytest.mark.parametrize("rel", [
    ".devcontainer/devcontainer.json",
    ".devcontainer.json",
])
def test_open_proceeds_when_either_config_path_exists(
        tmp_path, rows, monkeypatch, rel):
    """Both are the paths the devcontainer CLI reads; either one is a config."""
    (tmp_path / "acme").mkdir()
    cfg = tmp_path / "acme" / rel
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text("{}")
    monkeypatch.setattr(actions.reap_config, "load",
                        lambda: {"workspaces_dir": str(tmp_path)})
    called = []
    monkeypatch.setattr(actions.opener, "open_repo",
                        lambda repo_url, **kw: called.append(repo_url) or "uri")
    assert actions.open_project("acme")["uri"] == "uri"
    assert len(called) == 1


def test_provision_explains_a_fresh_clone_without_a_config(
        tmp_path, rows, monkeypatch):
    """provision has no folder to preflight before devopen clones, so the check
    runs when `devcontainer up` fails: by then the clone is on disk, and the
    bare exit 1 becomes an instruction instead."""
    monkeypatch.setattr(actions.reap_config, "load",
                        lambda: {"workspaces_dir": str(tmp_path)})

    def fake_open(repo_url, **kw):
        (tmp_path / "acme").mkdir()   # the clone devopen made, no config in it
        raise actions.opener.DevopenError("devcontainer up failed (exit 1).")

    monkeypatch.setattr(actions.opener, "open_repo", fake_open)
    with pytest.raises(actions.ActionError) as excinfo:
        actions.provision("nickbrett1/acme", on_log=lambda line: None)
    message = str(excinfo.value)
    assert "no devcontainer config" in message
    assert ".devcontainer/devcontainer.json" in message


def test_provision_keeps_devopens_error_when_the_config_exists(
        tmp_path, rows, monkeypatch):
    """A failure on a devcontainer-ready repo is something else — do not
    mislabel it as a missing config."""
    monkeypatch.setattr(actions.reap_config, "load",
                        lambda: {"workspaces_dir": str(tmp_path)})

    def fake_open(repo_url, **kw):
        cfg = tmp_path / "acme" / ".devcontainer" / "devcontainer.json"
        cfg.parent.mkdir(parents=True)
        cfg.write_text("{}")
        raise actions.opener.DevopenError("devcontainer up failed (exit 1).")

    monkeypatch.setattr(actions.opener, "open_repo", fake_open)
    with pytest.raises(actions.ActionError) as excinfo:
        actions.provision("nickbrett1/acme", on_log=lambda line: None)
    assert "devcontainer up failed" in str(excinfo.value)
    assert "no devcontainer config" not in str(excinfo.value)


# -- name resolution --------------------------------------------------------


def test_an_unknown_name_is_an_action_error(rows):
    for verb in (actions.close_project, actions.open_project):
        with pytest.raises(actions.ActionError) as excinfo:
            verb("nope")
        assert "unknown project" in str(excinfo.value)
