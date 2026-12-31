import builtins
import json
from datetime import datetime
import io
import stat
import socket
import shlex
from pathlib import Path
import subprocess
from contextlib import contextmanager
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import pytest

from dkitchen import ding


THREAD_ID = "00000000-0000-4000-8000-000000000001"
OTHER_ID = "00000000-0000-4000-8000-000000000002"
_ALLOWED_SOCKET_ROOTS: set[Path] = set()


@pytest.fixture
def sock_dir():
    """Short `/tmp`-rooted directory so AF_UNIX socket paths stay under macOS's 104-byte sun_path limit."""
    with TemporaryDirectory(prefix="dk-", dir="/tmp") as directory:
        root = Path(directory)
        resolved = root.resolve()
        _ALLOWED_SOCKET_ROOTS.add(resolved)
        try:
            yield root
        finally:
            _ALLOWED_SOCKET_ROOTS.discard(resolved)


@pytest.fixture(autouse=True)
def isolated_state_and_no_real_queue(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(ding, "unwrapped_tasks", lambda **kwargs: [])
    run = subprocess.run
    popen = subprocess.Popen

    def guarded_run(argv, *args, **kwargs):
        if isinstance(argv, (list, tuple)) and Path(argv[0]).name == "codex" and any(
                action in argv for action in ("queue", "exec", "resume")):
            pytest.fail("tests must not queue messages to real sessions")
        return run(argv, *args, **kwargs)

    def guarded_popen(argv, *args, **kwargs):
        if isinstance(argv, (list, tuple)) and Path(argv[0]).name == "codex" and any(
                action in argv for action in ("queue", "exec", "resume")):
            pytest.fail("tests must not message real sessions through codex")
        return popen(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", guarded_run)
    monkeypatch.setattr(subprocess, "Popen", guarded_popen)
    connect = socket.socket.connect

    def guarded_connect(sock, address):
        if sock.family == socket.AF_UNIX:
            resolved = Path(address).resolve()
            if not any(resolved.is_relative_to(root) for root in (tmp_path, *_ALLOWED_SOCKET_ROOTS)):
                pytest.fail("tests must not connect to real App Server sockets")
        return connect(sock, address)

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)


def thread(thread_id=THREAD_ID, name="Build", cwd="/repo", status="idle"):
    return {"id": thread_id, "name": name, "cwd": cwd, "status": {"type": status},
            "preview": "first user message is not a final reply"}


@contextmanager
def server_calls(call):
    yield call


class Connection:
    def __init__(self, replies):
        self.replies = iter(replies)
        self.requests = []
        self.closed = False
        self.cont_frame = SimpleNamespace(skip_utf8_validation=False)

    def close(self):
        self.closed = True

    def settimeout(self, timeout):
        assert 0 < timeout <= 60

    def send(self, message):
        self.requests.append(json.loads(message))

    def recv(self):
        reply = next(self.replies)
        if isinstance(reply, str):
            return reply
        request_id = self.requests[-1]["id"]
        return json.dumps({"id": request_id, **reply})


def page(items, cursor=None):
    return {"result": {"data": [{"items": items}], "nextCursor": cursor}}


def final(text):
    return {"type": "agentMessage", "phase": "final_answer", "text": text}


def test_latest_final_and_read_only_protocol():
    ws = Connection([
        {"result": {}},
        {"result": {"data": [
            {"items": [final("older"), final("answer"), {"type": "userMessage"},
                       {"type": "commandExecution"}]},
        ], "nextCursor": "unused"}},
    ])
    assert ding.read_reply(ding.initialize(ws), THREAD_ID) == "answer"
    assert [r["method"] for r in ws.requests] == [
        "initialize", "initialized", "thread/turns/list",
    ]
    assert ws.requests[0]["params"]["capabilities"] == {"experimentalApi": True}
    assert ws.requests[2]["params"] == {
        "threadId": THREAD_ID, "limit": 1, "sortDirection": "desc", "itemsView": "full",
    }


def test_pagination():
    ws = Connection([{"result": {}}, page([], "next"),
                     page([{"type": "agentMessage", "phase": "commentary", "text": "busy"}], "older"),
                     page([final("answer")])])
    assert ding.read_reply(ding.initialize(ws), THREAD_ID) == "answer"
    assert ws.requests[-1]["params"]["cursor"] == "older"
    assert all(request["params"]["limit"] == 1 for request in ws.requests[2:])


@pytest.mark.parametrize("reply, message", [
    (page([]), "No final reply"),
    ({"error": {"code": -1, "message": "unknown thread"}}, "App Server error"),
    ("", "closed the connection"),
    ("not json", "Expecting value"),
    ("[]", "Malformed App Server response"),
    ({"result": {}}, "Malformed App Server turns page"),
    (page([{"type": "agentMessage", "phase": "final_answer", "text": None}]),
     "Malformed App Server final reply"),
])
def test_no_reply_and_bad_responses(reply, message):
    with pytest.raises(ValueError, match=message):
        ding.read_reply(ding.initialize(Connection([{"result": {}}, reply])), THREAD_ID)


def test_repeated_cursor():
    ws = Connection([{"result": {}}, page([], "same"), page([], "same")])
    with pytest.raises(ValueError, match="pagination cursor"):
        ding.read_reply(ding.initialize(ws), THREAD_ID)


def test_request_deadline(monkeypatch):
    ticks = iter([0, 0, 61])
    monkeypatch.setattr(ding.time, "monotonic", lambda: next(ticks))
    with pytest.raises(TimeoutError, match="Timed out"):
        ding.read_reply(ding.initialize(Connection([])), THREAD_ID)


def test_rpc_deadline_restarts_for_each_call(monkeypatch):
    elapsed = [0]
    monkeypatch.setattr(ding.time, "monotonic", lambda: elapsed[0])
    call = ding.initialize(Connection([{"result": {}}, {"result": {}}, {"result": {}}]))
    elapsed[0] = 59
    assert call("thread/read", {"threadId": THREAD_ID}) == {}
    elapsed[0] = 118
    assert call("thread/read", {"threadId": OTHER_ID}) == {}


def test_socket_discovery(sock_dir):
    (sock_dir / "ordinary-file").touch()
    with pytest.raises(ValueError, match="Found 0"):
        ding.discover_socket(sock_dir)
    with socket.socket(socket.AF_UNIX) as first, socket.socket(socket.AF_UNIX) as second:
        first.bind(str(sock_dir / "first"))
        assert ding.discover_socket(sock_dir) == str(sock_dir / "first")
        second.bind(str(sock_dir / "second"))
        with pytest.raises(ValueError, match="Found 2"):
            ding.discover_socket(sock_dir)
        # One live socket + one stale socket: picks the sole live socket cleanly.
        second.listen(5)
        assert ding.discover_socket(sock_dir) == str(sock_dir / "second")
        # Two live sockets: never guesses by mtime; raises MultipleSocketsError with both sockets.
        first.listen(5)
        ding.os.utime(sock_dir / "first", (1000, 1000))
        ding.os.utime(sock_dir / "second", (2000, 2000))
        with pytest.raises(ding.MultipleSocketsError, match="Found 2 live") as exc:
            ding.discover_socket(sock_dir)
        assert exc.value.sockets == [str(sock_dir / "first"), str(sock_dir / "second")]
        assert str(sock_dir / "first") in str(exc.value) and str(sock_dir / "second") in str(exc.value)


def test_managed_daemon_alias_and_stale_peer(sock_dir, monkeypatch, isolated_codex_daemon):
    directory = sock_dir / "s"
    directory.mkdir()
    monkeypatch.setattr(ding, "SOCKET_DIRECTORY", directory)
    control = sock_dir / "control.sock"
    control.symlink_to(directory / "primary")

    def version(argv, **options):
        assert argv == ["codex", "app-server", "daemon", "version"]
        assert options["timeout"] and options["stdin"] == subprocess.DEVNULL
        return SimpleNamespace(stdout=json.dumps({"status": "running", "socketPath": str(control)}))

    monkeypatch.setattr(ding, "daemon_socket", isolated_codex_daemon)
    monkeypatch.setattr(subprocess, "run", version)
    with socket.socket(socket.AF_UNIX) as primary, socket.socket(socket.AF_UNIX) as stale:
        primary.bind(str(directory / "primary"))
        primary.listen()
        stale.bind(str(directory / "stale"))
        assert ding.socket_path(None) == str(control.resolve())
        assert ding.socket_candidates(None) == [str(control.resolve())]
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("explicit socket must bypass discovery"))
    assert ding.socket_path("/manual") == ding.socket_for_thread(THREAD_ID, "/manual") == "/manual"


@pytest.mark.parametrize("result", [FileNotFoundError(), subprocess.CalledProcessError(2, "codex"),
                                    subprocess.TimeoutExpired("codex", 3), "invalid", '{"status":"stopped"}',
                                    '{"status":"running","socketPath":"relative"}'])
def test_daemon_version_falls_back_to_legacy_discovery(monkeypatch, isolated_codex_daemon, result):
    def version(*args, **kwargs):
        if isinstance(result, Exception):
            raise result
        return SimpleNamespace(stdout=result)

    monkeypatch.setattr(ding, "daemon_socket", isolated_codex_daemon)
    monkeypatch.setattr(subprocess, "run", version)
    monkeypatch.setattr(ding, "discover_socket", lambda directory: "/legacy")
    assert ding.socket_path(None) == ding.socket_for_thread(THREAD_ID, None) == "/legacy"


def test_desktop_401_does_not_hide_managed_thread_or_ambiguity(monkeypatch):
    sockets = ["/primary", "/desktop-one.sock", "/desktop-two.sock"]
    monkeypatch.setattr(ding, "routing_sockets", lambda explicit: (sockets[0], sockets))
    threads = {"/primary": thread()}

    def server(path):
        if path not in threads:
            raise ding.AppServerUnauthorized("401 Unauthorized")
        return server_calls(lambda method, params: {"data": [threads[path]], "thread": threads[path]})

    monkeypatch.setattr(ding, "app_server", server)
    assert ding.resolve_target("Build", None, None) == THREAD_ID
    assert ding.socket_for_thread(THREAD_ID, None) == "/primary"
    threads[sockets[1]] = thread(OTHER_ID)
    with pytest.raises(ValueError, match="2 matches"):
        ding.resolve_target("Build", None, None)
    threads[sockets[1]] = thread()
    with pytest.raises(ValueError, match="matched 2"):
        ding.socket_for_thread(THREAD_ID, None)
    threads["/primary"] = thread(status="notLoaded")
    assert ding.socket_for_thread(THREAD_ID, None) == sockets[1]
    del threads["/primary"]
    with pytest.raises(ValueError, match="401 Unauthorized"):
        ding.socket_for_thread(THREAD_ID, None)
    sockets[0] = "/desktop-primary.sock"
    with pytest.raises(ValueError, match="401 Unauthorized"):
        ding.resolve_target("Build", None, None)


@pytest.mark.parametrize("code", [401, 403])
def test_only_websocket_401_is_unauthorized(sock_dir, monkeypatch, code):
    import websocket

    def reject(*args, **kwargs):
        raise websocket.WebSocketBadStatusException("handshake", code, "rejected")

    monkeypatch.setattr(websocket, "create_connection", reject)
    path = str(sock_dir / "desktop-test.sock")
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(path)
        server.listen()
        with pytest.raises(ding.AppServerUnavailable) as exc, ding.app_server(path):
            pytest.fail("rejected handshake")
    assert isinstance(exc.value, ding.AppServerUnauthorized) == (code == 401)


def test_multi_socket_probes_all_daemons_for_name_uuid_role_and_run(tmp_path, monkeypatch, capsys):
    s1, s2 = str(tmp_path / "a.sock"), str(tmp_path / "b.sock")
    monkeypatch.setattr(ding, "discover_socket", lambda directory: (_ for _ in ()).throw(
        ding.MultipleSocketsError(f"Found 2 live App Server sockets: {s1}, {s2}", [s1, s2])))

    daemons = {
        s1: {THREAD_ID: thread(THREAD_ID, "Alpha", "/repo-a", "idle")},
        s2: {OTHER_ID: thread(OTHER_ID, "Beta", "/repo-b", "idle")},
    }
    probed = []

    def fake_server(path, *, deadline=None):
        probed.append(path)
        def call(method, params):
            if method == "thread/list":
                return {"data": list(daemons[path].values())}
            if method == "thread/read":
                tid = params["threadId"]
                if tid not in daemons[path]:
                    raise ding.AppServerError("thread not found")
                return {"thread": daemons[path][tid]}
            raise AssertionError(f"unexpected method {method}")
        return server_calls(call)

    delivered = []
    monkeypatch.setattr(ding, "app_server", fake_server)
    monkeypatch.setattr(ding, "deliver_message", lambda tid, msg, path, cid, **modes: (
        delivered.append((tid, msg, path)) or {"outcome": "started", "error": None}))

    # Unique match by name on second daemon routes cleanly to s2.
    assert ding.main(["send", "Beta", "--message", "hi beta"]) == 0
    assert delivered[-1] == (OTHER_ID, "hi beta", s2)
    assert s1 in probed and s2 in probed

    # Unique match by UUID routes cleanly to s2.
    delivered.clear()
    assert ding.main(["send", OTHER_ID, "--message", "hi uuid"]) == 0
    assert delivered[-1] == (OTHER_ID, "hi uuid", s2)

    # Shared-DB case: same UUID loaded (active) on s2, notLoaded on s1 -> routes cleanly to s2.
    daemons[s1][OTHER_ID] = thread(OTHER_ID, "Beta", "/repo-b", "notLoaded")
    daemons[s2][OTHER_ID] = thread(OTHER_ID, "Beta", "/repo-b", "active")
    assert ding.main(["send", OTHER_ID, "--message", "hi loaded"]) == 0
    assert delivered[-1] == (OTHER_ID, "hi loaded", s2)
    assert ding.main(["send", "Beta", "--message", "hi loaded name"]) == 0
    assert delivered[-1] == (OTHER_ID, "hi loaded name", s2)

    # Ambiguous UUID: loaded on one daemon, unexpected status (not notLoaded) on peer -> refuse.
    daemons[s1][OTHER_ID] = thread(OTHER_ID, "Beta", "/repo-b", "systemError")
    daemons[s2][OTHER_ID] = thread(OTHER_ID, "Beta", "/repo-b", "active")
    delivered.clear()
    capsys.readouterr()
    assert ding.main(["send", OTHER_ID, "--message", "unexpected peer status"]) == 1
    err = capsys.readouterr().err
    assert delivered == []
    assert s1 in err and s2 in err

    # Ambiguous UUID: both daemons have OTHER_ID loaded -> refuse and list both sockets.
    daemons[s1][OTHER_ID] = thread(OTHER_ID, "Beta", "/repo-b", "idle")
    delivered.clear()
    capsys.readouterr()
    assert ding.main(["send", OTHER_ID, "--message", "ambiguous uuid"]) == 1
    err = capsys.readouterr().err
    assert delivered == []
    assert s1 in err and s2 in err and OTHER_ID in err

    # Ambiguous UUID: both daemons have OTHER_ID notLoaded -> refuse and list both sockets.
    daemons[s1][OTHER_ID] = thread(OTHER_ID, "Beta", "/repo-b", "notLoaded")
    daemons[s2][OTHER_ID] = thread(OTHER_ID, "Beta", "/repo-b", "notLoaded")
    assert ding.main(["send", OTHER_ID, "--message", "both unloaded"]) == 1
    err = capsys.readouterr().err
    assert delivered == []
    assert s1 in err and s2 in err

    # Ambiguous name across daemons (different UUIDs with same name) -> refuse and list both sockets & targets.
    third_id = "00000000-0000-4000-8000-000000000003"
    daemons[s1] = {THREAD_ID: thread(THREAD_ID, "Dup", "/repo-a", "idle")}
    daemons[s2] = {third_id: thread(third_id, "Dup", "/repo-b", "notLoaded")}
    assert ding.main(["send", "Dup", "--message", "ambiguous name"]) == 1
    err = capsys.readouterr().err
    assert delivered == []
    assert s1 in err and s2 in err and THREAD_ID in err and third_id in err

    # Zero matches by name -> refuse and list every probed socket.
    assert ding.main(["send", "NoSuchSession", "--message", "missing name"]) == 1
    err = capsys.readouterr().err
    assert delivered == []
    assert "Probed sockets:" in err and s1 in err and s2 in err

    # Zero matches by UUID -> refuse and list every probed socket.
    missing_id = "00000000-0000-4000-8000-000000000099"
    assert ding.main(["send", missing_id, "--message", "missing uuid"]) == 1
    err = capsys.readouterr().err
    assert delivered == []
    assert "Probed sockets:" in err and s1 in err and s2 in err

    # Explicit --socket bypasses probing and routes straight to the chosen socket.
    assert ding.main(["send", missing_id, "--socket", s1, "--message", "explicit"]) == 0
    assert delivered[-1] == (missing_id, "explicit", s1)

    # Role held by Codex thread probes all live sockets and routes to the matching daemon.
    from dkitchen import config
    monkeypatch.setattr(config, "load", lambda *a: config.Config(root=tmp_path, repo="example/project"))
    with monkeypatch.context() as env:
        env.setenv("CODEX_THREAD_ID", third_id)
        assert ding.main(["role", "take", "Designer"]) == 0
    assert ding.main(["send", "--role", "Designer", "--message", "hi role"]) == 0
    assert delivered[-1] == (third_id, "hi role", s2)

    # `ding run` task-exit callback probes live sockets and delivers to the daemon hosting thread_id.
    record = tmp_path / "run.jsonl"
    monkeypatch.setattr(ding, "task_exit_code", lambda cmd, env=None: (0, None))
    assert ding.main(["run", third_id, "--message", "done", "--record", str(record), "--", "true"]) == 0
    assert delivered[-1] == (third_id, "done", s2)

    # Probe failure on one live socket must fail closed (refuse to route) for both name and UUID lookups.
    daemons[s1] = {THREAD_ID: thread(THREAD_ID, "Alpha", "/repo-a", "idle")}
    daemons[s2] = {third_id: thread(third_id, "Beta", "/repo-b", "idle")}

    def flaky_server(path, *, deadline=None):
        if path == s1:
            raise TimeoutError("daemon timed out")
        return fake_server(path, deadline=deadline)

    monkeypatch.setattr(ding, "app_server", flaky_server)
    delivered.clear()
    capsys.readouterr()
    assert ding.main(["send", "Beta", "--message", "partial name"]) == 1
    err = capsys.readouterr().err
    assert delivered == []
    assert "refusing to route on partial results" in err
    assert f"{s1} (probe failed: daemon timed out)" in err and s2 in err

    assert ding.main(["send", third_id, "--message", "partial uuid"]) == 1
    err = capsys.readouterr().err
    assert delivered == []
    assert "refusing to route on partial results" in err
    assert f"{s1} (probe failed: daemon timed out)" in err and s2 in err


def test_invalid_issue_before_connect(capsys, monkeypatch):
    def unexpected(*args):
        pytest.fail("invalid issue must not connect")
    monkeypatch.setattr(ding.socket, "socket", unexpected)
    with pytest.raises(SystemExit) as exc:
        ding.main(["read", "--issue", "0"])
    assert exc.value.code == 2
    assert "positive issue number" in capsys.readouterr().err


def test_help_and_missing_dependency(capsys, monkeypatch):
    original_import = builtins.__import__

    def without_websocket(name, *args, **kwargs):
        if name == "websocket":
            raise ImportError("not installed")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", without_websocket)
    with pytest.raises(SystemExit) as exc:
        ding.main(["--help"])
    assert exc.value.code == 0
    capsys.readouterr()
    assert ding.main(["read", THREAD_ID, "--socket", "/nonexistent"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "reinstall dkitchen" in captured.err


@pytest.mark.parametrize("reply, status", [(page([final("answer")]), 0), (page([]), 1)])
def test_cli_explicit_socket_output_and_cleanup(sock_dir, monkeypatch, capsys, reply, status):
    websocket = pytest.importorskip("websocket")

    ws = Connection([{"result": {}}, reply])
    sockets = []

    def connect(url, **kwargs):
        sockets.append(kwargs["socket"])
        assert url == "ws://localhost/"
        assert kwargs["suppress_origin"] is True
        return ws

    def unexpected_discovery(*args):
        pytest.fail("explicit socket must bypass discovery")

    monkeypatch.setattr(websocket, "create_connection", connect)
    monkeypatch.setattr(ding, "discover_socket", unexpected_discovery)
    path = str(sock_dir / "server")
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(path)
        server.listen(1)
        assert ding.main(["read", THREAD_ID, "--socket", path]) == status
    captured = capsys.readouterr()
    assert captured.out == ("answer\n" if status == 0 else "")
    assert bool(captured.err) == bool(status)
    assert ws.closed
    assert sockets[0].fileno() == -1


def test_status_protocol():
    status = {"type": "active", "activeFlags": ["waitingOnUserInput"]}
    ws = Connection([{"result": {}}, {"result": {"thread": {"status": status}}}])
    assert ding.read_status(ding.initialize(ws), THREAD_ID) == status
    assert [r["method"] for r in ws.requests] == ["initialize", "initialized", "thread/read"]
    assert ws.requests[-1]["params"] == {"threadId": THREAD_ID, "includeTurns": False}


@pytest.mark.parametrize("status", [None, "active", {}, {"type": None}])
def test_invalid_status(status):
    ws = Connection([{"result": {}}, {"result": {"thread": {"status": status}}}])
    with pytest.raises(ValueError, match="thread status"):
        ding.read_status(ding.initialize(ws), THREAD_ID)


def test_status_cli(capsys, monkeypatch):
    def query(thread_id, path, *, status_only):
        assert (thread_id, path, status_only) == (THREAD_ID, "/test.sock", True)
        return {"type": "active", "activeFlags": []}

    monkeypatch.setattr(ding, "query", query)
    assert ding.main(["status", THREAD_ID, "--socket", "/test.sock"]) == 0
    assert json.loads(capsys.readouterr().out) == {"type": "active", "activeFlags": []}


@pytest.mark.parametrize("name, expected", [("【#57】消融实验", "【#57】消融实验"), (None, None), ("", None)])
def test_info_protocol_keeps_unnamed_sessions_unnamed(name, expected):
    status = {"type": "idle", "activeFlags": []}
    ws = Connection([{"result": {}}, {"result": {"thread": {
        "id": THREAD_ID.upper(), "name": name, "cwd": "/work/worktree-57", "status": status, "turns": []}}}])
    assert ding.read_info(ding.initialize(ws), THREAD_ID) == {
        "id": THREAD_ID, "name": expected, "cwd": "/work/worktree-57", "status": status}
    assert [r["method"] for r in ws.requests] == ["initialize", "initialized", "thread/read"]
    assert ws.requests[-1]["params"] == {"threadId": THREAD_ID, "includeTurns": False}


@pytest.mark.parametrize("thread, error", [
    (None, "Malformed App Server thread"),
    ({"id": "nope", "cwd": "/w", "status": {"type": "idle"}}, "thread ID"),
    ({"id": THREAD_ID, "name": 3, "cwd": "/w", "status": {"type": "idle"}}, "thread metadata"),
    ({"id": THREAD_ID, "cwd": "relative", "status": {"type": "idle"}}, "thread metadata"),
    ({"id": THREAD_ID, "cwd": "/w", "status": {}}, "thread metadata"),
    ({"id": OTHER_ID, "cwd": "/w", "status": {"type": "idle"}}, "different thread"),
])
def test_invalid_info(thread, error):
    ws = Connection([{"result": {}}, {"result": {"thread": thread}}])
    with pytest.raises(ValueError, match=error):
        ding.read_info(ding.initialize(ws), THREAD_ID)


@pytest.mark.parametrize("target", [["#42"], ["--issue", "42"], ["Build"]])
def test_info_cli_resolves_targets_and_prints_json(issue_data, monkeypatch, capsys, target):
    calls = []

    def call(method, params):
        calls.append((method, params))
        if method == "thread/list":
            return {"data": [thread()]}
        return {"thread": thread(name="【#42】构建", cwd="/work/repo")}

    monkeypatch.setattr(ding, "app_server", lambda path: server_calls(call))
    assert ding.main(["info", *target, "--socket", "/test.sock"]) == 0
    assert calls[-1] == ("thread/read", {"threadId": THREAD_ID, "includeTurns": False})
    assert all(method in {"thread/list", "thread/read"} for method, _ in calls)
    captured = capsys.readouterr()
    assert captured.out == '{"id": "%s", "name": "【#42】构建", "cwd": "/work/repo", ' \
                           '"status": {"type": "idle"}}\n' % THREAD_ID
    assert captured.err == ""


def test_info_cli_reports_failures(monkeypatch, capsys):
    monkeypatch.setattr(ding, "app_server", lambda path: server_calls(lambda *a: {"thread": None}))
    assert ding.main(["info", THREAD_ID, "--socket", "/test.sock"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Malformed App Server thread" in captured.err


@pytest.mark.parametrize("missing", ["--cwd", "--name", "--message"])
def test_new_requires_options(tmp_path, monkeypatch, capsys, missing):
    monkeypatch.setattr(ding, "app_server", lambda *a: pytest.fail("must not connect"))
    options = {"--cwd": str(tmp_path), "--name": "Build", "--message": "Start"}
    argv = ["new"]
    for flag, value in options.items():
        if flag != missing:
            argv.extend([flag, value])
    with pytest.raises(SystemExit) as exc:
        ding.main(argv)
    assert exc.value.code == 2
    assert missing in capsys.readouterr().err


def test_new_rejects_message_and_message_file(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(ding, "app_server", lambda *a: pytest.fail("must not connect"))
    note = tmp_path / "note.md"
    note.write_text("Start", encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        ding.main(["new", "--cwd", str(tmp_path), "--name", "Build",
                   "--message", "Start", "--message-file", str(note)])
    assert exc.value.code == 2
    assert "not allowed with argument" in capsys.readouterr().err


@pytest.mark.parametrize("name", ["", " \t\n", "\u2003"])
def test_new_rejects_blank_name_like_rename(tmp_path, monkeypatch, capsys, name):
    monkeypatch.setattr(ding, "socket_path", lambda *a: pytest.fail("blank name must not look up"))
    with pytest.raises(SystemExit) as exc:
        ding.main(["new", "--cwd", str(tmp_path), "--name", name, "--message", "Start"])
    assert exc.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "--name must contain non-whitespace text" in captured.err


@pytest.mark.parametrize("invalid", ["missing-dir", "file", "empty-cwd",
                                   "blank-message", "empty-message", "blank-stdin", "empty-stdin",
                                   "blank-file", "empty-file", "missing-file"])
def test_new_validates_before_socket_lookup(tmp_path, monkeypatch, capsys, invalid):
    monkeypatch.setattr(ding, "socket_path", lambda *a: pytest.fail("must validate before socket lookup"))
    monkeypatch.chdir(tmp_path)
    cwd, message_option = str(tmp_path), ["--message", "Start"]
    if invalid == "missing-dir":
        cwd = str(tmp_path / "missing")
    elif invalid == "file":
        cwd = str(tmp_path / "file")
        Path(cwd).touch()
    elif invalid == "empty-cwd":
        cwd = ""
    else:
        text = " \t\r\n" if invalid.startswith("blank") else ""
        if invalid.endswith("stdin"):
            monkeypatch.setattr(ding.sys, "stdin", io.StringIO(text))
            message_option = ["--message", "-"]
        elif invalid.endswith("file"):
            note = tmp_path / "note.md"
            if invalid != "missing-file":
                note.write_text(text, encoding="utf-8")
            message_option = ["--message-file", str(note)]
        else:
            message_option = ["--message", text]
    assert ding.main(["new", "--cwd", cwd, "--name", "Build", *message_option]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "new validation" in captured.err
    assert ("--cwd" if invalid in {"missing-dir", "file", "empty-cwd"} else
            "note.md" if invalid == "missing-file" else "--message") in captured.err


def ticket_repo(tmp_path, template=None):
    text = 'repo = "example/project"\n'
    if template is not None:
        text += f"[sessions]\nname = {json.dumps(template)}\n"
    (tmp_path / ".dkitchen.toml").write_text(text, encoding="utf-8")
    return tmp_path


@pytest.mark.parametrize("template, expected", [
    (None, "【#57】Ablation {seed}"), ("{repo}#{issue:04d} {name}", "example/project#0057 Ablation {seed}"),
])
def test_new_issue_formats_name_and_asks_for_owner_line(tmp_path, monkeypatch, capsys, template, expected):
    cwd = ticket_repo(tmp_path, template)
    requests = []

    def call(method, params):
        requests.append((method, params))
        return {"thread/start": {"thread": {"id": THREAD_ID}}, "thread/name/set": {},
                "turn/start": {"turn": {"id": "turn-1", "status": "inProgress"}}}[method]

    for function in ("gh_json", "gh_records", "github_repository"):
        monkeypatch.setattr(ding, function, lambda *a: pytest.fail("must not read GitHub"))
    monkeypatch.setattr(ding, "ticket_owners", lambda repo, number: [])
    monkeypatch.setattr(ding, "app_server", lambda path: server_calls(call))
    assert ding.main(["new", "--cwd", str(cwd), "--issue", "57", "--name", "Ablation {seed}",
                      "--message", "Brief", "--socket", "/test.sock"]) == 0
    assert requests[1] == ("thread/name/set", {"threadId": THREAD_ID, "name": expected})
    assert requests[2][1]["input"] == [{"type": "text", "text":
        "You own ticket example/project#57. Before anything else, run `ding claim example/project#57` "
        "and do what it prints.\n\nBrief"}]
    assert capsys.readouterr().out == THREAD_ID + "\n"


def test_new_issue_still_needs_a_name(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(ding, "socket_path", lambda *a: pytest.fail("must not look up a socket"))
    with pytest.raises(SystemExit) as exc:
        ding.main(["new", "--cwd", str(ticket_repo(tmp_path)), "--issue", "57", "--message", "Start"])
    assert exc.value.code == 2
    assert "--name" in capsys.readouterr().err


@pytest.mark.parametrize("issue", ["0", "-3"])
def test_new_issue_must_be_positive(tmp_path, monkeypatch, capsys, issue):
    monkeypatch.setattr(ding, "socket_path", lambda *a: pytest.fail("must not look up a socket"))
    with pytest.raises(SystemExit) as exc:
        ding.main(["new", "--cwd", str(tmp_path), "--issue", issue, "--name", "Build", "--message", "Start"])
    assert exc.value.code == 2
    assert "positive issue number" in capsys.readouterr().err


def test_new_issue_with_blank_name_is_refused_before_the_template(tmp_path, monkeypatch, capsys):
    cwd = ticket_repo(tmp_path, "#{issue} {name}")
    monkeypatch.setattr(ding, "socket_path", lambda *a: pytest.fail("must not look up a socket"))
    with pytest.raises(SystemExit) as exc:
        ding.main(["new", "--cwd", str(cwd), "--issue", "57", "--name", " \t", "--message", "Start"])
    assert exc.value.code == 2
    assert "--name must contain non-whitespace text" in capsys.readouterr().err


@pytest.mark.parametrize("failure", ["template", "repository"])
def test_new_issue_config_failure_creates_nothing(tmp_path, monkeypatch, capsys, failure):
    if failure == "template":
        cwd = ticket_repo(tmp_path, "{title}")
    else:
        cwd = tmp_path
        real_run = subprocess.run

        def gh_repo_view(argv, *args, **kwargs):
            if argv[:3] == ["gh", "repo", "view"]:
                return subprocess.CompletedProcess(argv, 1, "", "no git remotes found")
            return real_run(argv, *args, **kwargs)

        monkeypatch.setattr(subprocess, "run", gh_repo_view)
    monkeypatch.setattr(ding, "app_server", lambda *a: pytest.fail("must not connect"))
    assert ding.main(["new", "--cwd", str(cwd), "--issue", "57", "--name", "Build", "--message", "Start"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert ("{title}" if failure == "template" else "no git remotes found") in captured.err


@pytest.mark.parametrize("source, status, explicit_socket", [
    ("argument", "inProgress", True), ("stdin", "completed", False), ("file", "inProgress", False),
])
def test_new_protocol_and_exact_text(tmp_path, monkeypatch, capsys, source, status, explicit_socket):
    cwd = tmp_path / "project space" / "nested"
    cwd.mkdir(parents=True)
    (tmp_path / "work").symlink_to(cwd, target_is_directory=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    message = '  Review "quoted"; $(not-shell)\r\n世界\n'
    name = "  检查\n配置  "
    thread_id = "00000000-0000-4000-8000-0000000000ab"
    requests, opened, closed = [], [], []

    def call(method, params):
        requests.append((method, params))
        return {"thread/start": {"thread": {"id": "{" + thread_id.upper() + "}"}},
                "thread/name/set": {}, "turn/start": {"turn": {"id": "turn-1", "status": status}}}[method]

    @contextmanager
    def server(path):
        opened.append(path)
        try:
            yield call
        finally:
            closed.append(path)

    def discover(directory):
        assert not explicit_socket
        assert directory == ding.SOCKET_DIRECTORY
        return "/test.sock"

    monkeypatch.setattr(ding, "app_server", server)
    monkeypatch.setattr(ding, "discover_socket", discover)
    monkeypatch.setattr(ding, "resolve_target", lambda *a: pytest.fail("new has no target"))
    monkeypatch.setattr(ding, "deliver_message", lambda *a: pytest.fail("first message must not queue"))
    monkeypatch.setattr(ding, "send_task", lambda *a: pytest.fail("first message must not use send"))
    message_option = ["--message", message]
    if source == "stdin":
        monkeypatch.setattr(ding.sys, "stdin", io.StringIO(message))
        message_option = ["--message", "-"]
    elif source == "file":
        (tmp_path / "note.md").write_bytes(message.encode("utf-8"))
        message_option = ["--message-file", "note.md"]
    options = ["--socket", "/test.sock"] if explicit_socket else []
    assert ding.main(["new", "--cwd", "work", "--name", name, *message_option, *options]) == 0
    assert requests == [
        ("thread/start", {"cwd": str(cwd), "ephemeral": False}),
        ("thread/name/set", {"threadId": thread_id, "name": name}),
        ("turn/start", {"threadId": thread_id, "input": [{"type": "text", "text": message}]}),
    ]
    assert opened == closed == ["/test.sock"]
    captured = capsys.readouterr()
    assert captured.out == thread_id + "\n"
    assert captured.err == ""
    assert not (tmp_path / "state/ding").exists()


@pytest.mark.parametrize("point", ["socket lookup", "connection"])
@pytest.mark.parametrize("error", [OSError("unavailable"), KeyboardInterrupt()])
def test_new_connection_failure_never_creates(tmp_path, monkeypatch, capsys, point, error):
    def fail(*args):
        raise error

    monkeypatch.setattr(ding, "socket_path", fail if point == "socket lookup" else lambda *a: "/test.sock")
    monkeypatch.setattr(ding, "app_server", fail if point == "connection" else
                        lambda *a: pytest.fail("socket lookup failed"))
    assert ding.main(["new", "--cwd", str(tmp_path), "--name", "Build", "--message", "Start"]) == (
        130 if isinstance(error, KeyboardInterrupt) else 1)
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "new connection" in captured.err
    assert "creation is unconfirmed" not in captured.err
    assert THREAD_ID not in captured.err


@pytest.mark.parametrize("stage", ["thread/start", "thread/name/set", "turn/start"])
@pytest.mark.parametrize("error", [ding.AppServerError("request rejected"), TimeoutError("response lost"),
                                  ding.AppServerUnavailable("connection closed"), KeyboardInterrupt()])
def test_new_failure_preserves_session_without_retry(tmp_path, monkeypatch, capsys, stage, error):
    requests, connections = [], []
    stages = ["thread/start", "thread/name/set", "turn/start"]

    def call(method, params):
        requests.append(method)
        if method == stage:
            raise error
        return {"thread": {"id": THREAD_ID}}

    def server(path):
        connections.append(path)
        return server_calls(call)

    monkeypatch.setattr(ding, "app_server", server)
    assert ding.main(["new", "--cwd", str(tmp_path), "--name", "Build", "--message", "Start",
                      "--socket", "/test.sock"]) == (130 if isinstance(error, KeyboardInterrupt) else 1)
    assert requests == stages[:stages.index(stage) + 1]
    assert connections == ["/test.sock"]
    captured = capsys.readouterr()
    assert captured.out == ""
    assert f"new {stage}" in captured.err
    assert (str(error) or type(error).__name__) in captured.err
    assert "inspect Desktop or ding board before retrying" in captured.err
    if stage == "thread/start":
        assert "session creation is unconfirmed" in captured.err
        assert THREAD_ID not in captured.err
    else:
        assert f"session {THREAD_ID}" in captured.err


@pytest.mark.parametrize("reply", [{}, {"thread": None}, {"thread": []}, {"thread": {}},
                                   {"thread": {"id": None}}, {"thread": {"id": 7}},
                                   {"thread": {"id": "invalid"}}])
def test_new_rejects_invalid_thread_before_naming(tmp_path, monkeypatch, capsys, reply):
    requests = []

    def call(method, params):
        requests.append(method)
        return reply

    monkeypatch.setattr(ding, "app_server", lambda path: server_calls(call))
    assert ding.main(["new", "--cwd", str(tmp_path), "--name", "Build", "--message", "Start",
                      "--socket", "/test.sock"]) == 1
    assert requests == ["thread/start"]
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "new thread/start: Malformed App Server thread ID" in captured.err
    assert "session creation is unconfirmed" in captured.err


@pytest.mark.parametrize("turn", [None, [], {}, {"id": None, "status": "inProgress"},
                                  {"id": "", "status": "inProgress"}, {"id": 7, "status": "inProgress"},
                                  {"id": "turn-1"}, {"id": "turn-1", "status": "failed"},
                                  {"id": "turn-1", "status": "interrupted"},
                                  {"id": "turn-1", "status": "future-state"},
                                  {"id": "turn-1", "status": {}}])
def test_new_rejects_unaccepted_turn_and_keeps_id(tmp_path, monkeypatch, capsys, turn):
    requests = []

    def call(method, params):
        requests.append(method)
        return {"thread/start": {"thread": {"id": THREAD_ID}},
                "thread/name/set": {}, "turn/start": {"turn": turn}}[method]

    monkeypatch.setattr(ding, "app_server", lambda path: server_calls(call))
    assert ding.main(["new", "--cwd", str(tmp_path), "--name", "Build", "--message", "Start",
                      "--socket", "/test.sock"]) == 1
    assert requests == ["thread/start", "thread/name/set", "turn/start"]
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "new turn/start: App Server did not return an accepted turn" in captured.err
    assert f"session {THREAD_ID}" in captured.err
    assert "inspect Desktop or ding board before retrying" in captured.err


def test_send_persists_intent_before_delivery(monkeypatch, tmp_path):
    calls = []
    message = 'text "quoted"; $(not-shell)\nnext'

    def deliver(thread_id, text, path, client_id):
        intent, = records(tmp_path / "state/ding/sent.jsonl")
        assert intent["event"] == "send_intent"
        assert intent["outcome"] == "pending"
        assert intent["client_message_id"] == client_id
        assert intent["message"] == message
        calls.append((thread_id, text, path))
        return {"outcome": "started", "error": None}

    monkeypatch.setattr(ding, "deliver_message", deliver)
    assert ding.main(["send", THREAD_ID, "--socket", "/test.sock", "--message", message]) == 0
    assert calls == [(THREAD_ID, message, "/test.sock")]


def records(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


@pytest.mark.parametrize("status", ["active", "idle", "notLoaded", "systemError", "future-state", None])
def test_run_state_gate_and_durable_order(tmp_path, monkeypatch, status):
    path = tmp_path / "record.jsonl"
    child_calls = []
    command = ["program", "--message", "--socket", "--", "$(literal)"]
    calls = []
    client_id = [None]

    def child(argv, **kwargs):
        child_calls.append(argv)
        return 7, None

    def call(method, params):
        calls.append(method)
        intent, = records(path)
        assert intent["exit_code"] == 7
        assert intent["message"] == "message"
        client_id[0] = intent["client_message_id"]
        if method == "thread/read":
            if status is None:
                raise ValueError("Malformed App Server thread status.")
            return {"thread": thread(status="idle" if "thread/resume" in calls else status)}
        if method == "thread/resume":
            return {"thread": thread()}
        if method == "thread/queue/add":
            return {"queuedSubmission": {"id": "q", "clientUserMessageId": client_id[0],
                                         "input": params["input"]}}
        if method == "thread/turns/list":
            return {"data": []}
        if method == "thread/queue/start":
            return {"turn": started_turn(client_id[0])}
        pytest.fail(method)

    monkeypatch.setattr(ding, "task_exit_code", child)
    monkeypatch.setattr(ding, "app_server", lambda path, **kwargs: server_calls(call))
    assert ding.main(["run", THREAD_ID, "--socket", "/test.sock", "--message", "message",
                      "--record", str(path), "--", *command]) == 7
    assert child_calls == [command]
    events = records(path)
    assert [e["event"] for e in events] == ["task_exit", "notification"]
    assert events[0]["run_id"] == events[1]["run_id"]
    assert events[0]["client_message_id"] == events[1]["client_message_id"]
    expected = "queued_behind_active" if status == "active" else (
        "started" if status in {"idle", "notLoaded"} else "failed")
    assert events[1]["outcome"] == expected
    assert calls.count("thread/queue/add") == (1 if expected != "failed" else 0)
    assert calls.count("thread/queue/start") == (1 if expected == "started" else 0)
    assert events[1]["queued_submission_id"] == ("q" if expected != "failed" else None)
    assert events[1]["turn_id"] == ("turn-1" if expected == "started" else None)
    assert events[1]["turn_status"] == ("inProgress" if expected == "started" else None)


@pytest.mark.parametrize("resolved", [False, True])
def test_run_socket_or_query_failure_prevents_delivery(tmp_path, monkeypatch, resolved):
    path = tmp_path / "record.jsonl"
    calls = []
    monkeypatch.setattr(ding, "task_exit_code", lambda command, **kwargs: (0, None))

    def discover(directory):
        assert records(path)[0]["exit_code"] == 0
        if not resolved:
            raise ValueError("Found 0 sockets")
        return "/resolved.sock"

    def call(method, params):
        calls.append(method)
        raise OSError("unavailable")

    monkeypatch.setattr(ding, "discover_socket", discover)
    monkeypatch.setattr(ding, "app_server", lambda path, **kwargs: server_calls(call))
    assert ding.main(["run", THREAD_ID, "--message", "m", "--record", str(path), "--", "task"]) == 0
    assert calls == (["thread/read"] if resolved else [])
    assert records(path)[1]["outcome"] == "failed"
    assert records(path)[1]["error"]


def test_real_child_output_and_notification_failure(tmp_path, monkeypatch, capfd):
    path = tmp_path / "record.jsonl"
    counter = tmp_path / "calls.txt"
    calls = []

    def deliver(*args, **kwargs):
        calls.append(args)
        return {"outcome": "failed", "error": "notification unavailable"}

    monkeypatch.setattr(ding, "deliver_message", deliver)
    code = "import pathlib,sys; pathlib.Path(sys.argv[1]).open('a').write('run\\n'); print('out'); print('err', file=sys.stderr); sys.exit(6)"
    assert ding.main(["run", THREAD_ID, "--socket", "/test.sock", "--message", "m", "--record", str(path),
                      "--", ding.sys.executable, "-c", code, str(counter)]) == 6
    assert counter.read_text() == "run\n"
    assert len(calls) == 1
    captured = capfd.readouterr()
    assert captured.out == "out\n"
    assert "err\n" in captured.err
    assert records(path)[0]["exit_code"] == 6
    assert records(path)[1]["outcome"] == "failed"


def test_signal_and_missing_task_exit_codes(tmp_path):
    import signal

    assert ding.task_exit_code([str(tmp_path / "absent")])[0] == 127
    code = "import os,signal; os.kill(os.getpid(), signal.SIGTERM)"
    assert ding.task_exit_code([ding.sys.executable, "-c", code]) == (128 + signal.SIGTERM, None)


def test_record_unwritable_prevents_task(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(ding, "task_exit_code", lambda command, **kwargs: pytest.fail("must not start task"))
    assert ding.main(["run", THREAD_ID, "--message", "m", "--record", str(tmp_path), "--", "task"]) == 1
    assert "directory" in capsys.readouterr().err


def test_exit_record_failure_prevents_network(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(ding, "task_exit_code", lambda command, **kwargs: (0, None))
    monkeypatch.setattr(ding, "query", lambda *a, **kw: pytest.fail("must persist exit first"))

    def fail_write(*args):
        raise OSError("disk full")

    monkeypatch.setattr(ding, "append_jsonl", fail_write)
    assert ding.main([
        "run", THREAD_ID, "--message", "m", "--record", str(tmp_path / "exit.jsonl"), "--", "task",
    ]) == 1
    assert "disk full" in capsys.readouterr().err


def test_run_requires_command(tmp_path):
    with pytest.raises(SystemExit) as exc:
        ding.main(["run", THREAD_ID, "--message", "m", "--record", str(tmp_path / "exit.jsonl"), "--"])
    assert exc.value.code == 2


def test_keyboard_interrupt_reaps_child(monkeypatch):
    import signal

    events = []

    class Child:
        def wait(self, timeout=None):
            events.append(("wait", timeout))
            if len(events) == 1:
                raise KeyboardInterrupt
            return -signal.SIGINT

        def send_signal(self, value):
            events.append(("signal", value))

    monkeypatch.setattr(ding.subprocess, "Popen", lambda command, **kwargs: Child())
    assert ding.task_exit_code(["task"]) == (130, None)
    assert events == [("wait", None), ("signal", signal.SIGINT), ("wait", 5)]


def test_notification_interrupt_preserves_task_exit(tmp_path, monkeypatch):
    path = tmp_path / "record.jsonl"
    monkeypatch.setattr(ding, "task_exit_code", lambda command, **kwargs: (7, None))

    def call(method, params):
        if method == "thread/read":
            return {"thread": thread()}
        if method == "thread/turns/list":
            return {"data": []}
        assert method == "thread/queue/add"
        raise KeyboardInterrupt

    monkeypatch.setattr(ding, "app_server", lambda path, **kwargs: server_calls(call))
    assert ding.main(["run", THREAD_ID, "--socket", "/test.sock", "--message", "m",
                      "--record", str(path), "--", "task"]) == 7
    assert records(path)[1]["error"] == "KeyboardInterrupt"
    assert records(path)[1]["outcome"] == "unknown"


def test_notification_record_failure_preserves_task_exit(tmp_path, monkeypatch, capsys):
    path = tmp_path / "record.jsonl"
    append_jsonl = ding.append_jsonl
    monkeypatch.setattr(ding, "task_exit_code", lambda command, **kwargs: (7, None))
    monkeypatch.setattr(ding, "deliver_message", lambda *args, **kwargs: {"outcome": "queued_behind_active", "error": None})

    def fail_notification(record, event):
        if event["event"] == "notification":
            raise OSError("disk full")
        append_jsonl(record, event)

    monkeypatch.setattr(ding, "append_jsonl", fail_notification)
    assert ding.main([
        "run", THREAD_ID, "--socket", "/test.sock", "--message", "m", "--record", str(path),
        "--", "task", "secret-argument",
    ]) == 7
    assert len(records(path)) == 1
    assert records(path)[0]["exit_code"] == 7
    assert "secret-argument" not in path.read_text()
    captured = capsys.readouterr()
    assert "notification record failed" in captured.err
    assert "disk full" in captured.err


def test_thread_list_pagination_and_metadata():
    ws = Connection([
        {"result": {}},
        {"result": {"data": [thread(name=None)], "nextCursor": "next"}},
        {"result": {"data": [thread(name="duplicate"), thread(OTHER_ID, "Other")]}},
    ])
    threads = ding.list_threads(ding.initialize(ws))
    assert [(value["id"], value["name"]) for value in threads] == [
        (THREAD_ID, THREAD_ID), (OTHER_ID, "Other"),
    ]
    assert [request["method"] for request in ws.requests] == [
        "initialize", "initialized", "thread/list", "thread/list",
    ]
    assert ws.requests[-1]["params"]["cursor"] == "next"
    assert ws.requests[-1]["params"]["archived"] is False
    assert ws.requests[-1]["params"]["useStateDbOnly"] is True
    assert "subAgent" in ws.requests[-1]["params"]["sourceKinds"]


@pytest.mark.parametrize("data", [None, [None], [thread(name=42)],
                                  [thread(cwd="relative")], [thread(status=None)],
                                  [thread(thread_id="not-a-uuid")]])
def test_invalid_thread_list(data):
    with pytest.raises(ValueError, match="Malformed App Server"):
        ding.list_threads(lambda *args: {"data": data})


def test_thread_list_rejects_repeated_cursor():
    with pytest.raises(ValueError, match="pagination cursor"):
        ding.list_threads(lambda *args: {"data": [], "nextCursor": "same"})


def test_uuid_and_unambiguous_issue_targets_are_local(monkeypatch):
    monkeypatch.setattr(ding, "app_server", lambda *a: pytest.fail("must not connect"))
    monkeypatch.setattr(ding, "socket_path", lambda *a: pytest.fail("must not discover socket"))
    monkeypatch.setattr(ding, "github_repository", lambda: "example/project")
    issues = []

    def issue_session(number, path=None, repo=None):
        issues.append((number, path, repo))
        return OTHER_ID

    monkeypatch.setattr(ding, "issue_session", issue_session)
    assert ding.resolve_target(THREAD_ID.upper(), None, None) == THREAD_ID
    assert ding.resolve_target("#42", None, "/test.sock") == OTHER_ID
    assert ding.resolve_target(None, 7, "/other.sock") == OTHER_ID
    assert issues == [(42, "/test.sock", "example/project"), (7, "/other.sock", "example/project")]
    with pytest.raises(ValueError, match="positive issue number"):
        ding.resolve_target("#zero", None, None)


@pytest.mark.parametrize("target", [
    "example/project#42",
    "https://github.com/example/project/issues/42",
    "https://github.com/example/project/issues/42#issuecomment-123",
    "https://github.com/example/project/pull/42",
    "https://github.com/example/project/pull/42#issuecomment-123",
    "https://github.com/example/project/issues/42/",
    "https://github.com/example/project/issues/42?query=1",
    "https://github.com/example/project/issues/42?notification_referrer_id=NT_1#issuecomment-123",
])
def test_explicit_issue_target_uses_its_repository(monkeypatch, tmp_path, target):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GH_REPO", "wrong/repository")
    monkeypatch.setattr(ding, "github_repository", lambda: pytest.fail("must not discover repository"))
    monkeypatch.setattr(ding, "app_server", lambda *a: pytest.fail("must not connect"))
    calls = []

    def gh(arguments):
        calls.append(arguments)
        if "--paginate" in arguments:
            return [[{"body": f"Codex owner: {THREAD_ID}"}]]
        return {"body": f"Codex owner: {OTHER_ID}"}

    monkeypatch.setattr(ding, "gh_json", gh)
    assert ding.resolve_target(target, None, "/test.sock") == THREAD_ID
    assert calls == [
        ["api", "repos/example/project/issues/42"],
        ["api", "--paginate", "--slurp", "repos/example/project/issues/42/comments?per_page=100"],
    ]


@pytest.mark.parametrize("target", [
    "#0", "#-1", "#abc", "example/project#0", "example/project#-1",
    "example/project#abc", "example/project#", "example/project#42#extra",
    "example/project/extra#42", "example//project#42", "/project#42", "example/#42",
    "example/..#42", "./project#42",
    "éxample/project#42", "example/pro%2Fject#42",
    "http://github.com/example/project/issues/42",
    "https://example.com/example/project/issues/42",
    "https://github.com.evil/example/project/issues/42",
    "https://user@github.com/example/project/issues/42",
    "https://github.com:443/example/project/issues/42",
    "https://github.com/example/project/issues/0",
    "https://github.com/example/project/issues/-1",
    "https://github.com/example/project/issues/abc",
    "https://github.com/example/project/issues/42/extra",
    "https://github.com/example/../issues/42",
    "https://github.com/example/project/discussions/42",
])
def test_invalid_issue_targets_fail_before_lookup(monkeypatch, target):
    for function in ("github_repository", "gh_json", "gh_records", "app_server"):
        monkeypatch.setattr(ding, function, lambda *a, **kw: pytest.fail("invalid target must not look up"))
    with pytest.raises(ValueError, match="Issue (target|URL)"):
        ding.resolve_target(target, None, "/test.sock")


@pytest.mark.parametrize("target, names, expected", [
    ("Build", ["Build", "Other"], THREAD_ID),
    ("Build #42", ["Build #42", "Other"], THREAD_ID),
    ("Review / Build #42", ["Review / Build #42", "Other"], THREAD_ID),
    ("Build", ["Build", "Build"], "Found 2"),
    ("Missing", ["Build", "Other"], "Found 0"),
    ("build", ["Build", "Other"], "Found 0"),
])
def test_exact_name_target_and_candidates(monkeypatch, target, names, expected):
    values = [thread(THREAD_ID, names[0]), thread(OTHER_ID, names[1], cwd="/other-repo")]
    monkeypatch.setattr(ding, "app_server", lambda path: server_calls(lambda *a: {"data": values}))
    if expected == THREAD_ID:
        assert ding.resolve_target(target, None, "/test.sock") == THREAD_ID
    else:
        with pytest.raises(ValueError, match=expected) as exc:
            ding.resolve_target(target, None, "/test.sock")
        assert "Candidates" in str(exc.value)
        assert THREAD_ID in str(exc.value)
        assert OTHER_ID in str(exc.value)


def test_issue_owner_precedes_later_session_comment(monkeypatch):
    monkeypatch.setattr(ding, "github_repository", lambda: "example/project")
    monkeypatch.setattr(ding, "gh_json", lambda arguments: {
        "body": f"Codex owner: {THREAD_ID}\nCodex session: {THREAD_ID}",
    })
    monkeypatch.setattr(ding, "gh_records", lambda resource: [
        {"body": f"Codex session: {OTHER_ID}"},
    ])
    assert ding.issue_session(42) == THREAD_ID


def test_issue_latest_owner_across_all_comment_pages(monkeypatch):
    calls = []

    def gh(arguments):
        calls.append(arguments)
        if "--paginate" not in arguments:
            return {"body": f"Codex owner: {OTHER_ID}\nCodex owner: {THREAD_ID}\n"}
        return [[{"body": "Codex owner: invalid"}], [
            {"body": f"Codex owner: `{OTHER_ID}`\r\nCodex session: {THREAD_ID}\r\n"},
            {"body": f"Codex session: {THREAD_ID}"},
        ]]

    monkeypatch.setattr(ding, "github_repository", lambda: "example/project")
    monkeypatch.setattr(ding, "gh_json", gh)
    assert ding.issue_session(42) == OTHER_ID
    assert "--slurp" in calls[-1]
    assert calls[-1][-1].endswith("/42/comments?per_page=100")
    monkeypatch.setattr(ding, "gh_records", lambda *a: [{"body": "Codex owner: invalid"}])
    with pytest.raises(ValueError, match="last owner line"):
        ding.issue_session(42)


@pytest.fixture
def issue_data(monkeypatch):
    issue = {"body": f"Codex session: {THREAD_ID}", "created_at": "2026-01-01T00:00:00Z",
             "html_url": "https://github.com/example/project/issues/42"}
    comments = []
    monkeypatch.setattr(ding, "github_repository", lambda: "example/project")
    monkeypatch.setattr(ding, "gh_json", lambda arguments: issue)
    monkeypatch.setattr(ding, "gh_records", lambda resource: comments)
    monkeypatch.setattr(ding, "app_server", lambda *a: pytest.fail("unexpected App Server lookup"))
    return issue, comments


@pytest.mark.parametrize("body, comments, expected", [
    (f"Codex owner: {OTHER_ID}", [], OTHER_ID),
    (f"Codex session: invalid\nCodex owner: {THREAD_ID}",
     [f"Codex session: {OTHER_ID}", "Codex session: invalid"], THREAD_ID),
    (f"Codex owner: invalid\nCodex owner: {THREAD_ID}", [], THREAD_ID),
    (f"Codex owner: {OTHER_ID}", [f"Codex owner: {THREAD_ID}",
     f"Codex owner: {OTHER_ID}\nCodex owner: {THREAD_ID}", f"Codex session: {OTHER_ID}"], THREAD_ID),
    ("Codex owner: `01234567-89AB-4CDE-8F01-23456789ABCD`", [],
     "01234567-89ab-4cde-8f01-23456789abcd"),
])
def test_issue_owner_selection(issue_data, body, comments, expected):
    issue, records = issue_data
    issue["body"] = body
    records.extend({"body": text} for text in comments)
    assert ding.issue_session(42) == expected


@pytest.mark.parametrize("value", ["", "invalid"])
def test_latest_invalid_owner_refuses_without_session_fallback(issue_data, value):
    issue, comments = issue_data
    issue["body"] += f"\nCodex owner: {THREAD_ID}"
    comments.append({"body": f"Codex owner: {value}\nCodex session: {OTHER_ID}"})
    with pytest.raises(ValueError, match="last owner line"):
        ding.issue_session(42)


@pytest.mark.parametrize("spellings", [
    ["01234567-89ab-4cde-8f01-23456789abcd"],
    ["01234567-89ab-4cde-8f01-23456789abcd", "01234567-89AB-4CDE-8F01-23456789ABCD",
     "{01234567-89ab-4cde-8f01-23456789abcd}", "0123456789ab4cde8f0123456789abcd"],
])
def test_issue_unique_session_normalizes_repeated_mentions(issue_data, spellings):
    issue, comments = issue_data
    issue["body"] = f"Codex session: {spellings[0]}"
    comments.extend({"body": f"Codex session: `{value}`"} for value in spellings)
    assert ding.issue_session(42) == "01234567-89ab-4cde-8f01-23456789abcd"


@pytest.mark.parametrize("body, comments, expected", [
    ("No references", [], "No Codex session line"),
    (f"Codex session: {THREAD_ID}", ["Codex session: invalid"], "not a valid UUID"),
    ("Codex session: invalid", [f"Codex session: {THREAD_ID}"], "not a valid UUID"),
    ("Codex session:", [], "not a valid UUID"),
])
def test_issue_without_owner_refuses_missing_or_malformed_references(issue_data, body, comments, expected):
    issue, records = issue_data
    issue["body"] = body
    records.extend({"body": text} for text in comments)
    with pytest.raises(ValueError, match=expected):
        ding.issue_session(42)


def test_issue_ambiguity_details_count_comments_and_use_created_at(issue_data, monkeypatch):
    issue, comments = issue_data
    issue["body"] += f"\nCodex session: {OTHER_ID}"
    comments.extend([
        {"body": f"Codex session: {OTHER_ID}\nCodex session: {{{OTHER_ID}}}",
         "created_at": "2026-01-02T00:00:00Z", "updated_at": "2026-03-01T00:00:00Z",
         "html_url": issue["html_url"] + "#issuecomment-1"},
        {"body": f"Codex session: {OTHER_ID}", "created_at": "2026-01-03T00:00:00Z",
         "updated_at": "2026-01-03T00:00:00Z", "html_url": issue["html_url"] + "#issuecomment-2"},
    ])
    name = 'Review\n"candidate"\t'
    calls = []

    def call(method, params):
        calls.append((method, params))
        assert method == "thread/list"
        return {"data": [thread(name=name), thread(OTHER_ID, "Other", status="notLoaded")]}

    monkeypatch.setattr(ding, "app_server", lambda path: server_calls(call))
    with pytest.raises(ValueError) as exc:
        ding.issue_session(42, "/test.sock")
    message = str(exc.value)
    assert "2 different Codex sessions" in message
    assert f"{THREAD_ID}\t{ding.display_cell(name)}\tidle\t0\t2026-01-01T00:00:00Z\t{issue['html_url']}" in message
    assert f"{OTHER_ID}\tOther\tnotLoaded\t2\t2026-01-03T00:00:00Z\t{issue['html_url']}#issuecomment-2" in message
    assert "2026-03-01" not in message
    assert "session UUID or exact session name" in message
    assert len(calls) == 1


@pytest.mark.parametrize("failure", ["socket", "list_and_reads", "missing_one"])
def test_issue_ambiguity_survives_unavailable_metadata(issue_data, monkeypatch, failure):
    issue, comments = issue_data
    comments.append({"body": f"Codex session: {OTHER_ID}", "created_at": "2026-01-02T00:00:00Z",
                     "html_url": issue["html_url"] + "#issuecomment-1"})

    def call(method, params):
        if method == "thread/list" and failure == "missing_one":
            return {"data": [thread()]}
        raise ValueError("candidate metadata unavailable")

    def unavailable(path):
        raise OSError("socket unavailable")

    monkeypatch.setattr(ding, "app_server", unavailable if failure == "socket"
                        else lambda path: server_calls(call))
    with pytest.raises(ValueError, match="2 different Codex sessions") as exc:
        ding.issue_session(42, "/test.sock")
    message = str(exc.value)
    assert f"{OTHER_ID}\tunknown\tunknown\t1\t2026-01-02T00:00:00Z\t{issue['html_url']}#issuecomment-1" in message
    assert THREAD_ID in message
    assert "session UUID or exact session name" in message


@pytest.mark.parametrize("returned_id, expected_name, expected_status", [
    (OTHER_ID, "Archived", "notLoaded"),
    (THREAD_ID, "unknown", "unknown"),
    ("invalid", "unknown", "unknown"),
])
def test_issue_ambiguity_reads_metadata_missing_from_list(
        issue_data, monkeypatch, returned_id, expected_name, expected_status):
    issue, comments = issue_data
    comments.append({"body": f"Codex session: {OTHER_ID}"})
    calls = []

    def call(method, params):
        calls.append((method, params))
        if method == "thread/list":
            return {"data": [thread()]}
        assert (method, params) == ("thread/read", {"threadId": OTHER_ID, "includeTurns": False})
        return {"thread": thread(returned_id, "Archived", status="notLoaded")}

    monkeypatch.setattr(ding, "app_server", lambda path: server_calls(call))
    with pytest.raises(ValueError) as exc:
        ding.issue_session(42, "/test.sock")
    assert f"{OTHER_ID}\t{expected_name}\t{expected_status}\t1\tunknown\tunknown" in str(exc.value)
    assert len(calls) == 2


@pytest.mark.parametrize("action", ["send", "run", "read", "status"])
@pytest.mark.parametrize("target", [
    ["#42"], ["--issue", "42"], ["example/project#42"],
    ["https://github.com/example/project/issues/42#issuecomment-123"],
    ["https://github.com/example/project/pull/42"],
])
def test_ambiguous_issue_refuses_every_command_before_execution(
        issue_data, monkeypatch, tmp_path, capsys, action, target):
    issue, comments = issue_data
    comments.append({"body": f"Codex session: {OTHER_ID}"})
    paths = []

    def server(path):
        paths.append(path)
        return server_calls(lambda method, params: {"data": [thread(), thread(OTHER_ID, "Other", status="active")]})

    monkeypatch.setattr(ding, "app_server", server)
    for function in ("deliver_message", "task_exit_code", "run_task", "query"):
        monkeypatch.setattr(ding, function, lambda *a, **kw: pytest.fail("ambiguous target must not execute"))
    argv = [action, *target, "--socket", "/explicit.sock"]
    record = tmp_path / "exit.jsonl"
    if action in {"send", "run"}:
        argv.extend(["--message", "must not be delivered"])
    if action == "run":
        argv.extend(["--record", str(record), "--", "must-not-start"])
    assert ding.main(argv) == 1
    captured = capsys.readouterr()
    assert not captured.out
    assert "2 different Codex sessions" in captured.err
    assert THREAD_ID in captured.err and OTHER_ID in captured.err
    assert paths == ["/explicit.sock"]
    assert not record.exists()
    if action == "send":
        event, = records(tmp_path / "state/ding/sent.jsonl")
        assert event["thread_id"] is None
        assert event["outcome"] == "failed"
        assert event["target"] == "example/project#42"


@pytest.mark.parametrize("action", ["send", "run", "read", "status"])
@pytest.mark.parametrize("target", [
    ["#42"], ["--issue", "42"], ["example/project#42"],
    ["https://github.com/example/project/issues/42#issuecomment-123"],
    ["https://github.com/example/project/pull/42#discussion_r123"],
])
def test_issue_targets_work_for_every_command_and_log_canonical_target(
        issue_data, monkeypatch, tmp_path, action, target):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GH_REPO", "wrong/repository")
    discoveries, calls = [], []
    monkeypatch.setattr(ding, "github_repository", lambda: discoveries.append(True) or "example/project")

    def gh(arguments):
        assert arguments == ["api", "repos/example/project/issues/42"]
        return issue_data[0]

    def comments(resource):
        assert resource == "repos/example/project/issues/42/comments?per_page=100"
        return issue_data[1]

    def delivery(thread_id, message, path, client_id):
        calls.append((thread_id, message, path))
        return {"outcome": "started", "error": None}

    def run(args, command):
        calls.append((args.thread_id, args.message, args.socket))
        assert command == ["fake-task"]
        return 0

    def query(thread_id, path, *, status_only=False):
        calls.append((thread_id, path, status_only))
        return {"type": "idle"} if status_only else "final reply"

    monkeypatch.setattr(ding, "gh_json", gh)
    monkeypatch.setattr(ding, "gh_records", comments)
    monkeypatch.setattr(ding, "deliver_message", delivery)
    monkeypatch.setattr(ding, "run_task", run)
    monkeypatch.setattr(ding, "query", query)
    argv = [action, *target, "--socket", "/test.sock"]
    if action in {"send", "run"}:
        argv.extend(["--message", "test message"])
    if action == "run":
        argv.extend(["--record", str(tmp_path / "exit.jsonl"), "--", "fake-task"])
    assert ding.main(argv) == 0
    assert discoveries == ([True] if target[0] in {"#42", "--issue"} else [])
    assert calls == ([(THREAD_ID, "test message", "/test.sock")] if action in {"send", "run"}
                     else [(THREAD_ID, "/test.sock", action == "status")])
    if action == "send":
        intent, result = records(tmp_path / "state/ding/sent.jsonl")
        assert intent["target"] == result["target"] == "example/project#42"
        assert intent["thread_id"] == result["thread_id"] == THREAD_ID


@pytest.mark.parametrize("action", ["send", "run", "read", "status"])
def test_invalid_explicit_issue_refuses_every_command(monkeypatch, tmp_path, action):
    for function in ("github_repository", "gh_json", "gh_records", "app_server",
                     "deliver_message", "run_task", "query"):
        monkeypatch.setattr(ding, function, lambda *a, **kw: pytest.fail("invalid target must not execute"))
    argv = [action, "example/project#0", "--socket", "/test.sock"]
    if action in {"send", "run"}:
        argv.extend(["--message", "must not deliver"])
    if action == "run":
        argv.extend(["--record", str(tmp_path / "exit.jsonl"), "--", "must-not-start"])
    assert ding.main(argv) == 1
    assert not (tmp_path / "exit.jsonl").exists()
    if action == "send":
        event, = records(tmp_path / "state/ding/sent.jsonl")
        assert event["target"] == "example/project#0"
        assert event["outcome"] == "failed"


def test_issue_map_body_comments_and_optional_failure(monkeypatch):
    from dkitchen import github

    monkeypatch.setattr(ding, "github_repository", lambda: "example/project")
    queried = []

    def records(resource):
        queried.append(resource)
        return [{"number": 1, "comments": 0, "body": f"Codex session: {THREAD_ID}"},
                {"number": 2, "comments": 1, "body": "Codex session: invalid"},
                {"number": 3, "comments": 1, "body": f"Codex session: {THREAD_ID}", "pull_request": {}}]

    def rest_get(path, **kwargs):
        queried.append(path)
        if path == "repos/example/project/issues/2/comments?per_page=100&page=1":
            return [{"issue_url": "https://api.github.com/repos/example/project/issues/2",
                     "body": f"Codex session: {OTHER_ID}"}]
        return []

    monkeypatch.setattr(ding, "gh_records", records)
    monkeypatch.setattr(github, "rest_get", rest_get)
    assert ding.issue_map() == {THREAD_ID: {1}, OTHER_ID: {2}}
    assert queried == [
        "repos/example/project/issues?state=open&per_page=100",
        "repos/example/project/issues/2/comments?per_page=100&page=1",
    ]
    monkeypatch.setattr(ding, "github_repository", lambda: (_ for _ in ()).throw(FileNotFoundError("gh")))
    assert ding.issue_map() == {}


def test_issue_map_attributes_claimed_issues_only_to_latest_owner(monkeypatch):
    monkeypatch.setattr(ding, "github_repository", lambda: "example/project")
    issues = [
        {"number": 1, "body": f"Codex owner: {THREAD_ID}\nCodex session: {OTHER_ID}"},
        {"number": 2, "body": f"Codex session: {OTHER_ID}\nCodex session: {THREAD_ID}"},
        {"number": 3, "body": "Codex owner: invalid"},
        {"number": 4, "body": f"Codex owner: {THREAD_ID}", "pull_request": {}},
    ]
    comments_by_issue = {
        "repos/example/project/issues/1/comments?per_page=100": [
            {"issue_url": "https://api.github.com/repos/example/project/issues/1",
             "body": f"Codex session: {OTHER_ID}"},
        ],
        "repos/example/project/issues/3/comments?per_page=100": [
            {"issue_url": "https://api.github.com/repos/example/project/issues/3",
             "body": f"Codex owner: {THREAD_ID}\nCodex owner: {{{OTHER_ID}}}"},
            {"issue_url": "https://api.github.com/repos/example/project/issues/3",
             "body": f"Codex session: {THREAD_ID}"},
        ],
    }
    monkeypatch.setattr(ding, "gh_records", lambda resource:
                        comments_by_issue.get(resource, []) if "/comments" in resource else issues)
    assert ding.issue_map() == {THREAD_ID: {1, 2}, OTHER_ID: {2, 3}}


@pytest.mark.parametrize("owner", ["", "invalid"])
def test_issue_map_omits_invalid_latest_owner_without_losing_other_issues(monkeypatch, capsys, owner):
    monkeypatch.setattr(ding, "github_repository", lambda: "example/project")
    issues = [
        {"number": 1, "body": f"Codex owner: {THREAD_ID}"},
        {"number": 2, "body": f"Codex owner: {OTHER_ID}\nCodex session: {OTHER_ID}"},
        {"number": 3, "body": f"Codex session: {OTHER_ID}"},
    ]
    comments_by_issue = {
        "repos/example/project/issues/2/comments?per_page=100": [
            {"issue_url": "https://api.github.com/repos/example/project/issues/2",
             "body": f"Codex owner: {owner}\nCodex session: {THREAD_ID}"},
        ],
    }
    monkeypatch.setattr(ding, "gh_records", lambda resource:
                        comments_by_issue.get(resource, []) if "/comments" in resource else issues)
    assert ding.issue_map() == {THREAD_ID: {1}, OTHER_ID: {3}}
    warning = capsys.readouterr().err
    assert len(warning.splitlines()) == 1
    assert "issue #2" in warning and "invalid owner line" in warning


def test_issue_map_per_page_early_stop_log_skip_and_cache_invalidation(monkeypatch, tmp_path):
    from datetime import timezone
    from dkitchen import config, github

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(ding, "github_repository", lambda: "example/project")
    monkeypatch.setattr(
        config, "load",
        lambda *args: config.Config(root=tmp_path, repo="example/project", log=config.Log(issue=99)),
    )
    old_updated = "2026-10-01T00:00:00Z"
    issues = [
        # Multi-page issue with owner on the last page (page 3, 1 comment): pages 1-2 must not be fetched.
        {"number": 10, "comments": 201, "updated_at": old_updated, "body": ""},
        # Multi-page issue with owner only on page 1 (100 comments on p1, 1 on p2): must fetch pages 2 then 1.
        {"number": 20, "comments": 101, "updated_at": old_updated, "body": ""},
        # Configured [log] issue: must be skipped completely.
        {"number": 99, "comments": 1800, "updated_at": old_updated, "body": ""},
    ]
    page_calls: list[tuple[str, str | None]] = []
    pages = {
        "repos/example/project/issues/10/comments?per_page=100&page=3": (
            '"etag-10-3"',
            [{"issue_url": "https://api.github.com/repos/example/project/issues/10",
              "body": f"Codex owner: {THREAD_ID}"}],
        ),
        "repos/example/project/issues/20/comments?per_page=100&page=2": (
            '"etag-20-2"',
            [{"issue_url": "https://api.github.com/repos/example/project/issues/20",
              "body": "plain status update"}],
        ),
        "repos/example/project/issues/20/comments?per_page=100&page=1": (
            '"etag-20-1"',
            [{"issue_url": "https://api.github.com/repos/example/project/issues/20",
              "body": f"Codex owner: {OTHER_ID}"}]
            + [{"issue_url": "https://api.github.com/repos/example/project/issues/20",
                "body": "filler"} for _ in range(99)],
        ),
    }

    def fake_gh_json(arguments):
        assert arguments == ["api", "--paginate", "--slurp", "repos/example/project/issues?state=open&per_page=100"]
        return [issues]

    def fake_rest_run(argv, **kwargs):
        path = argv[-1]
        if_none_match = next(
            (argv[i + 1].split(": ", 1)[1] for i in range(len(argv) - 1)
             if argv[i] == "-H" and argv[i + 1].startswith("If-None-Match: ")),
            None,
        )
        page_calls.append((path, if_none_match))
        assert path in pages, f"unexpected page fetch: {path}"
        etag, body = pages[path]
        raw = f"HTTP/2 200 OK\r\nETag: {etag}\r\n\r\n{json.dumps(body)}"
        return subprocess.CompletedProcess(argv, 0, raw, "")

    monkeypatch.setattr(ding, "gh_json", fake_gh_json)
    monkeypatch.setattr(github.subprocess, "run", fake_rest_run)

    assert ding.issue_map() == {THREAD_ID: {10}, OTHER_ID: {20}}
    assert {path for path, _ in page_calls} == set(pages)
    # Only comment-page rest:* cache entries exist; no per-issue issue-map:* summary cache layer.
    cache_keys = [
        json.loads(p.read_text(encoding="utf-8"))["key"]
        for p in (tmp_path / "state/ding/github/cache").glob("*.json")
    ]
    assert len(cache_keys) == 3 and all(key.startswith("rest:") for key in cache_keys)

    # Second run with unchanged updated_at & comments reuses the comment-page disk cache (0 HTTP calls).
    page_calls.clear()
    assert ding.issue_map() == {THREAD_ID: {10}, OTHER_ID: {20}}
    assert page_calls == []

    # Updating issue #10's comments count invalidates only #10's comment page and sends If-None-Match.
    issues[0] = {**issues[0], "comments": 202, "updated_at": "2026-10-02T00:00:00Z"}
    pages["repos/example/project/issues/10/comments?per_page=100&page=3"] = (
        '"etag-10-3-v2"',
        [
            {"issue_url": "https://api.github.com/repos/example/project/issues/10",
             "body": f"Codex owner: {THREAD_ID}"},
            {"issue_url": "https://api.github.com/repos/example/project/issues/10",
             "body": f"Codex owner: {OTHER_ID}"},
        ],
    )
    assert ding.issue_map() == {OTHER_ID: {10, 20}}
    assert page_calls == [("repos/example/project/issues/10/comments?per_page=100&page=3", '"etag-10-3"')]

    # In-place edit (same comment count, bumped updated_at) also revalidates via If-None-Match.
    page_calls.clear()
    issues[0] = {**issues[0], "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    pages["repos/example/project/issues/10/comments?per_page=100&page=3"] = (
        '"etag-10-3-v3"',
        [
            {"issue_url": "https://api.github.com/repos/example/project/issues/10",
             "body": f"Codex owner: {THREAD_ID}"},
            {"issue_url": "https://api.github.com/repos/example/project/issues/10",
             "body": "edited comment"},
        ],
    )
    assert ding.issue_map() == {THREAD_ID: {10}, OTHER_ID: {20}}
    assert page_calls == [("repos/example/project/issues/10/comments?per_page=100&page=3", '"etag-10-3-v2"')]


def test_board_issue_column_uses_owner_attribution(monkeypatch, capsys):
    monkeypatch.setattr(ding, "github_repository", lambda: "example/project")
    monkeypatch.setattr(ding, "gh_records", lambda resource: [] if "/comments" in resource else [
        {"number": 42, "body": f"Codex owner: {THREAD_ID}\nCodex session: {OTHER_ID}"},
    ])

    def call(method, params):
        if method == "thread/list":
            return {"data": [thread(), thread(OTHER_ID, "Other")]}
        assert method == "thread/turns/list"
        return {"data": [{"items": [final("Ready")]}]}

    monkeypatch.setattr(ding, "app_server", lambda path: server_calls(call))
    assert ding.main(["board", "--all", "--socket", "/test.sock"]) == 0
    captured = capsys.readouterr()
    assert not captured.err
    assert [row.split("\t")[3] for row in captured.out.splitlines()[1:]] == ["#42", ""]


def test_gh_allows_lookup_over_ten_seconds(monkeypatch, tmp_path):
    def delayed_lookup(argv, *, capture_output, text, timeout=None, cwd=None):
        if argv[0] == "git":
            return subprocess.CompletedProcess(argv, 1, "", "not a git repository")
        if timeout < 12:
            raise subprocess.TimeoutExpired(argv, timeout)
        return subprocess.CompletedProcess(argv, 0, "example/project\n")

    monkeypatch.chdir(tmp_path)

    monkeypatch.setattr(ding.subprocess, "run", delayed_lookup)
    assert ding.github_repository() == "example/project"


def test_issue_lookup_failure_is_visible(monkeypatch, capsys):
    def failed_lookup():
        raise subprocess.TimeoutExpired(["gh", "repo", "view"], 60)

    monkeypatch.setattr(ding, "github_repository", failed_lookup)
    assert ding.issue_map() == {}
    captured = capsys.readouterr()
    assert not captured.out
    assert "issue" in captured.err.lower()
    assert "fail" in captured.err.lower()


@pytest.mark.parametrize("reply, expected", [
    ("状态: 完成\n在等: 无\n\nDetails", "状态: 完成\n在等: 无"),
    ("Summary\r\n \t\r\nDetails", "Summary"),
    ("Only one paragraph", "Only one paragraph"),
    ("", ""),
])
def test_reply_head(reply, expected):
    assert ding.reply_head(reply) == expected


def test_read_head_cli(monkeypatch, capsys):
    monkeypatch.setattr(ding, "query", lambda *a, **kw: "状态: 完成\n在等: 无\n\nLong details")
    assert ding.main(["read", THREAD_ID, "--head", "--socket", "/test.sock"]) == 0
    assert capsys.readouterr().out == "状态: 完成\n在等: 无\n"


@pytest.mark.parametrize("all_threads", [False, True])
def test_board_repo_worktree_scope_and_final_only(monkeypatch, tmp_path, capsys, all_threads):
    repo, worktree = tmp_path / "repo", tmp_path / "linked worktree"
    third_id = "00000000-0000-4000-8000-000000000003"
    values = [thread(cwd=str(repo / "src"), status="active"),
              thread(OTHER_ID, "Other", str(worktree / "src")),
              thread(third_id, "Outside", str(tmp_path / "repo-other"))]
    ws = Connection([
        {"result": {}},
        *([] if all_threads else [
            {"result": {"data": [value["id"] for value in values]}},
            *[{"result": {"thread": value}} for value in values],
        ]),
        {"result": {"data": values}},
        page([final("状态: 完成\n在等: 无\n\nLong details")]), page([]),
        *([page([final("Outside reply")])] if all_threads else []),
    ])
    monkeypatch.setattr(ding, "repository_roots", lambda: [repo, worktree])
    monkeypatch.setattr(ding, "app_server", lambda path: server_calls(ding.initialize(ws)))
    monkeypatch.setattr(ding, "issue_map", lambda: {THREAD_ID: {1}})
    assert ding.main(["board", "--socket", "/test.sock", *(["--all"] if all_threads else [])]) == 0
    output = capsys.readouterr().out
    lines = output.splitlines()
    assert len(lines) == (4 if all_threads else 3)
    assert lines[1].split("\t")[2:] == ["active", "#1", "状态: 完成 在等: 无", ""]
    assert lines[2].split("\t")[4:] == ["", ""]
    assert "first user message" not in output
    assert "Long details" not in output
    assert ("Outside" in output) == all_threads
    assert [request["method"] for request in ws.requests].count("initialize") == 1
    assert all(request["method"] in {"initialize", "initialized", "thread/list", "thread/turns/list",
                                                "thread/loaded/list", "thread/read"}
               for request in ws.requests)


def test_board_malformed_reply_fails_without_partial_output(monkeypatch, capsys):
    replies = iter([{"data": [thread()]}, {"data": [{"items": [final(None)]}]}])
    monkeypatch.setattr(ding, "app_server", lambda path: server_calls(lambda *a: next(replies)))
    assert ding.main(["board", "--all", "--socket", "/test.sock"]) == 1
    captured = capsys.readouterr()
    assert not captured.out
    assert "Malformed App Server final reply" in captured.err


def test_board_default_excludes_unloaded_threads(monkeypatch, tmp_path, capsys):
    values = [thread(cwd=str(tmp_path)),
              thread(OTHER_ID, "Unloaded", str(tmp_path), "notLoaded")]

    def call(method, params):
        if method == "thread/loaded/list":
            return {"data": [THREAD_ID]}
        if method == "thread/read":
            return {"thread": values[0]}
        if method == "thread/list":
            return {"data": values}
        assert method == "thread/turns/list"
        return {"data": [{"items": [final("Ready")]}]}

    monkeypatch.setattr(ding, "repository_roots", lambda: [tmp_path])
    monkeypatch.setattr(ding, "app_server", lambda path: server_calls(call))
    monkeypatch.setattr(ding, "issue_map", lambda: {})
    assert ding.main(["board", "--socket", "/test.sock"]) == 0
    output = capsys.readouterr().out
    assert len(output.splitlines()) == 2
    assert "Ready" in output
    assert "Unloaded" not in output


def test_repository_roots_include_linked_worktrees(monkeypatch, tmp_path):
    repo = tmp_path / "repository"
    linked = tmp_path / "linked worktree"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.com",
                    "commit", "--allow-empty", "-qm", "initial"], check=True)
    subprocess.run(["git", "-C", str(repo), "worktree", "add", "--detach", "-q", str(linked)], check=True)
    subdirectory = linked / "src"
    subdirectory.mkdir()
    monkeypatch.chdir(subdirectory)
    assert set(ding.repository_roots()) == {repo, linked}


def test_issue_and_positional_target_are_exclusive():
    with pytest.raises(SystemExit) as exc:
        ding.main(["read", THREAD_ID, "--issue", "1"])
    assert exc.value.code == 2


@pytest.mark.parametrize("sender, expected", [
    (None, "hello\n世界"), ("reviewer", "[from reviewer]\nhello\n世界"),
])
def test_message_source_prefix(sender, expected):
    assert ding.message_text("hello\n世界", None, sender) == expected


@pytest.mark.parametrize("sender", ["", " ", "two\nlines", "two\rlines"])
def test_source_requires_one_nonempty_line(sender):
    with pytest.raises(ValueError, match="single line"):
        ding.message_text("message", None, sender)


@pytest.mark.parametrize("input_kind", ["file", "stdin"])
def test_send_long_message_inputs_and_private_log(tmp_path, monkeypatch, input_kind):
    message = 'text "quoted"; $(not-shell)\r\n世界\n'
    queued = []
    monkeypatch.setattr(ding, "deliver_message", lambda *args: queued.append(args[:3]) or {"outcome": "started", "error": None})
    if input_kind == "file":
        file = tmp_path / "message.txt"
        file.write_bytes(message.encode())
        options = ["--message-file", str(file)]
    else:
        monkeypatch.setattr(ding.sys, "stdin", io.StringIO(message))
        options = ["--message", "-"]
    assert ding.main(["send", THREAD_ID, "--socket", "/test.sock", *options, "--from", "reviewer"]) == 0
    actual = f"[from reviewer]\n{message}"
    assert queued == [(THREAD_ID, actual, "/test.sock")]
    journal = tmp_path / "state/ding/sent.jsonl"
    intent, event = records(journal)
    assert event["sender"] == "reviewer"
    assert event["thread_id"] == THREAD_ID
    assert event["message"] == actual
    assert event["outcome"] == "started"
    assert intent["client_message_id"] == event["client_message_id"]
    assert event["error"] is None
    assert event["timestamp_ns"] > 0
    assert stat.S_IMODE(journal.stat().st_mode) == 0o600
    assert stat.S_IMODE(journal.parent.stat().st_mode) == 0o700


def test_send_log_tightens_existing_file_permissions(tmp_path, monkeypatch):
    journal = tmp_path / "state/ding/sent.jsonl"
    journal.parent.mkdir(parents=True)
    journal.write_text('{"old": true}\n')
    journal.chmod(0o644)
    monkeypatch.setattr(ding, "deliver_message", lambda *args: {"outcome": "started", "error": None})
    assert ding.main(["send", THREAD_ID, "--socket", "/test.sock", "--message", "message"]) == 0
    assert records(journal)[0] == {"old": True}
    assert len(records(journal)) == 3
    assert stat.S_IMODE(journal.stat().st_mode) == 0o600


@pytest.mark.parametrize("error, outcome, code", [
    (FileNotFoundError("socket missing"), "failed", 1),
    (TimeoutError("message confirmation timed out"), "unknown", 1),
    (KeyboardInterrupt(), "unknown", 130),
])
def test_send_failures_are_logged_without_retries(tmp_path, monkeypatch, capsys, error, outcome, code):
    calls = []

    def call(method, params):
        calls.append(method)
        if method == "thread/read" and outcome != "failed":
            return {"thread": thread()}
        if method == "thread/turns/list":
            return {"data": []}
        raise error

    monkeypatch.setattr(ding, "app_server", lambda path, **kwargs: server_calls(call))
    assert ding.main(["send", THREAD_ID, "--socket", "/test.sock", "--message", "secret-message"]) == code
    assert calls.count("thread/queue/add") <= 1
    intent, event = records(tmp_path / "state/ding/sent.jsonl")
    assert event["client_message_id"] == intent["client_message_id"]
    assert event["outcome"] == outcome
    assert event["error"]
    assert "secret-message" not in capsys.readouterr().err


def test_send_missing_target_is_logged_before_delivery(tmp_path, monkeypatch):
    monkeypatch.setattr(ding, "resolve_target", lambda *a: (_ for _ in ()).throw(ValueError("No candidates")))
    monkeypatch.setattr(ding, "deliver_message", lambda *a: pytest.fail("must not queue"))
    assert ding.main(["send", "Missing", "--message", "message"]) == 1
    event, = records(tmp_path / "state/ding/sent.jsonl")
    assert event["target"] == "Missing"
    assert event["thread_id"] is None
    assert event["outcome"] == "failed"


def test_send_result_log_failure_preserves_intent_without_repeat(monkeypatch, capsys, tmp_path):
    calls = []
    append = ding.append_jsonl

    def persist(path, event):
        if event["event"] == "send_result":
            raise OSError("disk full")
        append(path, event)

    monkeypatch.setattr(ding, "deliver_message", lambda *args: calls.append(args) or
                        {"outcome": "started", "error": None})
    monkeypatch.setattr(ding, "append_jsonl", persist)
    assert ding.main(["send", THREAD_ID, "--socket", "/test.sock", "--message", "message"]) == 1
    assert len(calls) == 1
    intent, = records(tmp_path / "state/ding/sent.jsonl")
    assert intent["event"] == "send_intent"
    error = capsys.readouterr().err
    assert "sent log failed" in error
    assert "delivery outcome: started" in error
    assert "do not blindly resend" in error


def test_send_unwritable_log_prevents_delivery(monkeypatch, tmp_path):
    state_file = tmp_path / "not-a-directory"
    state_file.touch()
    monkeypatch.setenv("XDG_STATE_HOME", str(state_file))
    monkeypatch.setattr(ding, "deliver_message", lambda *a: pytest.fail("must not queue"))
    assert ding.main(["send", THREAD_ID, "--socket", "/test.sock", "--message", "message"]) == 1


def test_run_message_file_and_source_preserve_task_exit(tmp_path, monkeypatch):
    message = tmp_path / "message.txt"
    message.write_text("done\n世界", encoding="utf-8")
    journal = tmp_path / "exit.jsonl"
    calls = []
    monkeypatch.setattr(ding, "task_exit_code", lambda *args, **kwargs: (7, None))
    monkeypatch.setattr(ding, "query", lambda *args, **kwargs: {"type": "idle"})
    monkeypatch.setattr(ding, "deliver_message", lambda *args, **kwargs: calls.append(args[:3]) or {"outcome": "started", "error": None})
    assert ding.main(["run", THREAD_ID, "--socket", "/test.sock", "--message-file", str(message),
                      "--from", "worker", "--record", str(journal), "--", "task"]) == 7
    assert calls == [(THREAD_ID, "[from worker]\ndone\n世界", "/test.sock")]
    assert records(journal)[0]["exit_code"] == 7
    assert not (tmp_path / "state/ding/sent.jsonl").exists()


def test_message_file_error_prevents_task_or_queue(tmp_path, monkeypatch):
    monkeypatch.setattr(ding, "task_exit_code", lambda *args, **kwargs: pytest.fail("must not start task"))
    assert ding.main(["run", THREAD_ID, "--message-file", str(tmp_path / "missing"),
                      "--record", str(tmp_path / "exit.jsonl"), "--", "task"]) == 1


def test_message_inputs_are_exclusive(tmp_path):
    with pytest.raises(SystemExit) as exc:
        ding.main(["send", THREAD_ID, "--message", "text", "--message-file", str(tmp_path / "file")])
    assert exc.value.code == 2


def test_rpc_waits_over_fifteen_seconds_but_notifications_do_not_reset_deadline(monkeypatch):
    elapsed = [0]
    monkeypatch.setattr(ding.time, "monotonic", lambda: elapsed[0])

    class DelayedConnection(Connection):
        def settimeout(self, timeout):
            self.timeout = timeout
            super().settimeout(timeout)

        def recv(self):
            delay = 20
            if self.timeout < delay:
                raise TimeoutError("Timed out")
            elapsed[0] += delay
            return super().recv()

    ws = DelayedConnection([{"result": {}}, {"result": {}},
                            '{"method": "notice"}', '{"method": "notice"}',
                            '{"method": "notice"}'])
    call = ding.initialize(ws)
    assert call("thread/read", {}) == {}
    with pytest.raises(TimeoutError, match="Timed out"):
        call("thread/read", {})
    assert elapsed[0] == 100


def test_thread_list_keeps_filters_on_every_page():
    calls = []

    def call(method, params):
        calls.append((method, params))
        return {"data": [], "nextCursor": "next" if len(calls) == 1 else None}

    assert ding.list_threads(call, cwd=["/repo/src"]) == []
    assert len(calls) == 2
    for method, params in calls:
        assert method == "thread/list"
        assert params["cwd"] == ["/repo/src"]
        assert params["archived"] is False
    assert calls[1][1]["cursor"] == "next"


def test_board_loaded_pagination_raw_paths_and_current_rows(tmp_path):
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    alias = tmp_path / "alias"
    alias.symlink_to(repo, target_is_directory=True)
    raw_cwd = str(alias / "src")
    calls = []
    new_id = "00000000-0000-4000-8000-000000000003"
    values = [thread(new_id, "Newly loaded", raw_cwd, "active"),
              thread(OTHER_ID, "Unloaded", raw_cwd, "notLoaded"),
              thread(THREAD_ID, "Failed", raw_cwd, "systemError"),
              thread("00000000-0000-4000-8000-000000000004", "Outside", str(tmp_path))]

    def call(method, params):
        calls.append((method, params))
        if method == "thread/loaded/list":
            if "cursor" not in params:
                return {"data": [THREAD_ID], "nextCursor": "next"}
            assert params["cursor"] == "next"
            return {"data": [THREAD_ID, OTHER_ID]}
        if method == "thread/read":
            assert params["includeTurns"] is False
            return {"thread": thread(params["threadId"], cwd=raw_cwd, status="systemError")}
        assert method == "thread/list"
        assert params["cwd"] == [raw_cwd]
        assert params["archived"] is False
        return {"data": values}

    assert ding.board_threads(call, [repo]) == [ding.thread_metadata(values[0])]
    assert [params["threadId"] for method, params in calls if method == "thread/read"] == [
        THREAD_ID, OTHER_ID,
    ]


@pytest.mark.parametrize("loaded_page", [
    {}, {"data": None}, {"data": [None]}, {"data": [12]}, {"data": ["invalid"]},
    {"data": [], "nextCursor": ""}, {"data": [], "nextCursor": 1},
    {"data": [], "nextCursor": "repeated"},
])
def test_board_rejects_bad_loaded_pages(loaded_page, tmp_path):
    with pytest.raises(ValueError, match="Malformed App Server"):
        ding.board_threads(lambda *args: loaded_page, [tmp_path])


@pytest.mark.parametrize("metadata", [
    None, thread(OTHER_ID), thread(name=5), thread(cwd="relative"), thread(status=None),
])
def test_board_rejects_bad_loaded_metadata(metadata, tmp_path):
    def call(method, params):
        if method == "thread/loaded/list":
            return {"data": [THREAD_ID]}
        assert method == "thread/read"
        return {"thread": metadata}

    with pytest.raises(ValueError, match="Malformed App Server|different thread ID"):
        ding.board_threads(call, [tmp_path])


@pytest.mark.parametrize("case", ["roots", "loaded", "outside"])
def test_empty_board_never_falls_back_to_global_list(case, tmp_path):
    def call(method, params):
        if method == "thread/loaded/list":
            return {"data": [] if case == "loaded" else [THREAD_ID]}
        assert method == "thread/read"
        return {"thread": thread(cwd="/outside")}

    assert ding.board_threads(call, [] if case == "roots" else [tmp_path]) == []


@pytest.mark.parametrize("name", ['Quoted "name"', "Line\nbreak", "Back\\slash", "世界"])
def test_displayed_name_matches_globally(monkeypatch, name):
    calls = []

    def call(method, params):
        calls.append(params)
        assert method == "thread/list"
        assert "searchTerm" not in params
        assert "cwd" not in params
        return {"data": [thread(name=name)]}

    monkeypatch.setattr(ding, "app_server", lambda path: server_calls(call))
    assert ding.resolve_target(ding.display_cell(name), None, "/test.sock") == THREAD_ID
    assert len(calls) == 1


def test_name_search_preserves_global_ambiguity(monkeypatch):
    def call(method, params):
        assert "searchTerm" not in params
        assert "cwd" not in params
        if "cursor" not in params:
            return {"data": [thread()], "nextCursor": "next"}
        return {"data": [thread(OTHER_ID, cwd="/other-repo")]}

    monkeypatch.setattr(ding, "app_server", lambda path: server_calls(call))
    with pytest.raises(ValueError, match="Found 2") as exc:
        ding.resolve_target("Build", None, "/test.sock")
    assert OTHER_ID in str(exc.value)


@pytest.mark.parametrize("target", ["Missing", r"Invalid\q"])
def test_name_search_fallback_keeps_global_candidates(monkeypatch, target):
    calls = []

    def call(method, params):
        calls.append(params)
        return {"data": [] if "searchTerm" in params else [thread()]}

    monkeypatch.setattr(ding, "app_server", lambda path: server_calls(call))
    with pytest.raises(ValueError, match="Found 0") as exc:
        ding.resolve_target(target, None, "/test.sock")
    assert THREAD_ID in str(exc.value)
    assert "searchTerm" not in calls[-1]
    assert len(calls) == 1


@pytest.mark.parametrize("address", [
    "uds:/tmp/cc-socks/1234.sock",
    "bridge:session-abc",
    "did:key:z6Mkexample",
])
def test_resolve_target_rejects_sendmessage_address(monkeypatch, address):
    monkeypatch.setattr(ding, "socket_path", lambda *a: pytest.fail("must reject before socket lookup"))
    with pytest.raises(ValueError, match="SendMessage address"):
        ding.resolve_target(address, None, None)


def test_resolve_target_caps_candidate_dump(monkeypatch):
    many = [thread(f"019d79cf-2377-74a1-8c84-00000000{i:04x}", f"Session-{i}") for i in range(35)]
    monkeypatch.setattr(ding, "app_server", lambda path: server_calls(lambda method, params: {"data": many}))
    with pytest.raises(ValueError, match="Found 0") as exc:
        ding.resolve_target("Nonexistent", None, "/test.sock")
    msg = str(exc.value)
    assert "Session-0" in msg and "Session-19" in msg and "Session-20" not in msg
    assert "... and 15 more" in msg


def test_send_positional_message(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(ding, "github_repository", lambda: "example/project")
    monkeypatch.setattr(ding, "resolve_target", lambda *a, **k: THREAD_ID)
    monkeypatch.setattr(ding, "discover_socket", lambda directory: "/s")
    received = []
    monkeypatch.setattr(ding, "deliver_message", lambda tid, msg, path, cid, **modes: (
        received.append((tid, msg, modes)) or {"outcome": "started", "error": None}))

    assert ding.main(["send", "#42", "positional hello"]) == 0
    assert received[-1][:2] == (THREAD_ID, "positional hello")

    assert ding.main(["send", "#42", "--from", "Orchestrator", "intermixed hi"]) == 0
    assert received[-1][:2] == (THREAD_ID, "[from Orchestrator]\nintermixed hi")

    assert ding.main(["send", "--issue", "42", "issue positional"]) == 0
    assert received[-1][:2] == (THREAD_ID, "issue positional")

    for bad_argv in [
        ["send", "#42", "both", "--message", "dup"],
        ["send", "--issue", "42", "both", "--message", "dup"],
        ["send", "--issue", "42", "one", "two"],
        ["send", "#42"],
        ["send"],
    ]:
        with pytest.raises(SystemExit) as exc:
            ding.main(bad_argv)
        assert exc.value.code == 2


@pytest.mark.parametrize("error", [FileNotFoundError("gh"), ValueError("bad JSON\nmore detail"),
                                  subprocess.TimeoutExpired(["gh"], 60)])
def test_board_issue_failure_warns_and_still_succeeds(monkeypatch, capsys, error):
    def fail():
        raise error

    monkeypatch.setattr(ding, "github_repository", fail)
    monkeypatch.setattr(ding, "app_server", lambda path: server_calls(
        lambda method, params: {"data": [thread(name="Legacy worker")]} if method == "thread/list" else {"data": []}))
    assert ding.main(["board", "--all", "--socket", "/test.sock"]) == 0
    output = capsys.readouterr()
    assert len(output.out.splitlines()) == 2
    assert "Legacy worker" in output.out
    assert len(output.err.splitlines()) == 1
    assert output.err.startswith("ding: issue lookup failed:")


@pytest.mark.parametrize("all_threads", [False, True])
def test_board_all_includes_unloaded_errors_and_outside(monkeypatch, tmp_path, capsys, all_threads):
    values = [thread(cwd=str(tmp_path)),
              thread(OTHER_ID, "Unloaded", str(tmp_path), "notLoaded"),
              thread("00000000-0000-4000-8000-000000000003", "Error", str(tmp_path), "systemError"),
              thread("00000000-0000-4000-8000-000000000004", "Outside", "/outside")]
    replies = []

    def call(method, params):
        if method == "thread/loaded/list":
            assert not all_threads
            return {"data": [THREAD_ID]}
        if method == "thread/read":
            assert not all_threads
            return {"thread": values[0]}
        if method == "thread/list":
            assert params["archived"] is False
            assert ("cwd" in params) is not all_threads
            return {"data": values}
        assert method == "thread/turns/list"
        replies.append(params["threadId"])
        return {"data": []}

    monkeypatch.setattr(ding, "repository_roots", lambda: [tmp_path])
    monkeypatch.setattr(ding, "app_server", lambda path: server_calls(call))
    monkeypatch.setattr(ding, "issue_map", lambda: {})
    assert ding.main(["board", "--socket", "/test.sock", *(["--all"] if all_threads else [])]) == 0
    assert replies == ([value["id"] for value in values] if all_threads else [THREAD_ID])
    assert len(capsys.readouterr().out.splitlines()) == (5 if all_threads else 2)


@pytest.mark.parametrize("returncode, stdout, stderr", [
    (1, "", "authentication failed"), (0, "invalid json", ""),
])
def test_gh_failure_leaves_issue_map_empty_with_warning(monkeypatch, capsys, tmp_path, returncode, stdout, stderr):
    def run(argv, *, capture_output, text, timeout=None, cwd=None):
        if argv[0] == "git":
            return subprocess.CompletedProcess(argv, 1, "", "not a git repository")
        assert argv[:3] == ["gh", "repo", "view"]
        assert capture_output and text
        assert timeout == 60
        return subprocess.CompletedProcess(argv, returncode, stdout, stderr)

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(ding.subprocess, "run", run)
    assert ding.issue_map() == {}
    assert capsys.readouterr().err.startswith("ding: issue lookup failed:")


@pytest.mark.parametrize("case", ["text", "fragmented", "invalid-text", "invalid-close"])
def test_app_server_utf8_validation_and_fragments(sock_dir, monkeypatch, case):
    websocket = pytest.importorskip("websocket")
    frames = websocket.ABNF
    response = json.dumps({"id": 2, "result": {"answer": "中文"}}, ensure_ascii=False).encode("utf-8")

    def frame(data, opcode=frames.OPCODE_TEXT, fin=1):
        return frames(fin=fin, opcode=opcode, mask_value=0, data=data).format()

    if case == "fragmented":
        split = response.index("中".encode("utf-8")) + 1
        payload = frame(response[:split], fin=0) + frame(response[split:], frames.OPCODE_CONT)
    elif case == "invalid-text":
        payload = frame(b'\xff')
    elif case == "invalid-close":
        payload = frame(b'\x03\xe8\xff', frames.OPCODE_CLOSE)
    else:
        payload = frame(response)
    payload = frame(b'{"id":1,"result":{}}') + payload + frame(b'\x03\xe8', frames.OPCODE_CLOSE)
    path = str(sock_dir / "server")
    peers = []
    connections = []
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(path)
        server.listen(1)

        def connect(url, **kwargs):
            peer, _ = server.accept()
            peers.append(peer)
            peer.sendall(payload)
            ws = websocket.WebSocket()
            ws.sock = kwargs["socket"]
            ws.connected = True
            connections.append(ws)
            return ws

        monkeypatch.setattr(websocket, "create_connection", connect)
        try:
            if case.startswith("invalid"):
                with pytest.raises(ValueError, match="utf-8|Invalid close frame"):
                    with ding.app_server(path) as call:
                        call("thread/read", {})
            else:
                with ding.app_server(path) as call:
                    assert call("thread/read", {}) == {"answer": "中文"}
            assert connections[0].cont_frame.skip_utf8_validation is True
            assert connections[0].frame_buffer.skip_utf8_validation is False
            assert not connections[0].connected
        finally:
            for peer in peers:
                peer.close()


MESSAGE_ID = "00000000-0000-4000-8000-000000000003"


def started_turn(client_id=MESSAGE_ID, status="inProgress"):
    return {"id": "turn-1", "status": status, "items": [
        {"type": "userMessage", "clientId": client_id, "content": [{"type": "text", "text": "message"}]},
    ]}


def delivery_server(monkeypatch, *, status="idle", resumed="idle", failure=None,
                    result_client=MESSAGE_ID, turn_status="inProgress", history=None):
    calls = []
    current_status = [status]
    submitted = [False]

    def call(method, params):
        calls.append((method, params))
        if method == "thread/read":
            return {"thread": thread(status=current_status[0])}
        if method == "thread/resume":
            assert params == {"threadId": THREAD_ID, "excludeTurns": True}
            current_status[0] = resumed
            return {"thread": thread(status=resumed)}
        if method == "thread/queue/add":
            submitted[0] = True
            assert params == {"threadId": THREAD_ID, "clientUserMessageId": MESSAGE_ID,
                              "input": [{"type": "text", "text": "message"}]}
            if failure == "add":
                raise OSError("lost add acknowledgement")
            return {"queuedSubmission": {"id": "submission-1", "clientUserMessageId": MESSAGE_ID,
                                         "input": params["input"]}}
        if method == "thread/queue/start":
            assert params == {"threadId": THREAD_ID, "queuedSubmissionId": "submission-1"}
            if failure == "start":
                raise OSError("lost start acknowledgement")
            return {"turn": started_turn(result_client, turn_status)}
        if method == "thread/turns/list":
            return {"data": (history or []) if submitted[0] else []}
        pytest.fail(f"unexpected mutation {method}")

    monkeypatch.setattr(ding, "app_server", lambda path, **kwargs: server_calls(call))
    return calls


@pytest.mark.parametrize("status", ["idle", "notLoaded"])
@pytest.mark.parametrize("turn_status", ["inProgress", "completed"])
def test_delivery_resumes_and_starts_exact_submission_without_codex(monkeypatch, status, turn_status):
    monkeypatch.setenv("PATH", "")
    calls = delivery_server(monkeypatch, status=status, turn_status=turn_status)
    result = ding.deliver_message(THREAD_ID, "message", "/test.sock", MESSAGE_ID, timeout=0.01)
    assert result["outcome"] == "started"
    assert result["turn_id"] == "turn-1"
    assert result["queued_submission_id"] == "submission-1"
    methods = [method for method, _ in calls]
    assert methods == (["thread/read", "thread/resume"] if status == "notLoaded" else ["thread/read"]) + [
        "thread/turns/list", "thread/queue/add", "thread/turns/list", "thread/read", "thread/queue/start",
    ]


def test_resume_active_race_acknowledges_queue(monkeypatch):
    calls = delivery_server(monkeypatch, status="notLoaded", resumed="active")
    result = ding.deliver_message(THREAD_ID, "message", "/test.sock", MESSAGE_ID,
                                  timeout=0.01)
    assert result["outcome"] == "queued_behind_active"
    assert result["queued_submission_id"] == "submission-1"
    assert [method for method, _ in calls] == ["thread/read", "thread/resume", "thread/queue/add"]


@pytest.mark.parametrize("status, failure", [("idle", "add"), ("idle", "start"), ("active", "add")])
@pytest.mark.parametrize("observed", [False, True])
def test_lost_ack_reconciles_readonly_and_never_resends(monkeypatch, status, failure, observed):
    calls = delivery_server(monkeypatch, status=status, failure=failure,
                            history=[started_turn()] if observed else [])
    result = ding.deliver_message(THREAD_ID, "message", "/test.sock", MESSAGE_ID, timeout=0.01)
    assert result["outcome"] == ("started" if observed else "unknown")
    assert sum(method == "thread/queue/add" for method, _ in calls) == 1
    assert sum(method == "thread/queue/start" for method, _ in calls) <= 1


def test_unrelated_turn_does_not_confirm_own_message(monkeypatch):
    calls = delivery_server(monkeypatch, result_client=OTHER_ID, history=[started_turn(OTHER_ID)])
    result = ding.deliver_message(THREAD_ID, "message", "/test.sock", MESSAGE_ID, timeout=0.01)
    assert result["outcome"] == "unknown"
    assert sum(method == "thread/queue/start" for method, _ in calls) == 1


@pytest.mark.parametrize("command", ["send", "run"])
@pytest.mark.parametrize("initial_status", ["active", "notLoaded"])
@pytest.mark.parametrize("flags", [[], ["waitingOnUserInput"]])
def test_active_delivery_acknowledged_immediately(tmp_path, monkeypatch, capsys, command, initial_status, flags):
    calls = []
    record = tmp_path / "state/ding/sent.jsonl" if command == "send" else tmp_path / "run.jsonl"
    child_calls = []

    def child(argv, **kwargs):
        child_calls.append(argv)
        return 7, None

    monkeypatch.setattr(ding, "task_exit_code", child)
    monkeypatch.setattr(ding, "time", SimpleNamespace(**vars(ding.time)))
    monkeypatch.setattr(ding.time, "sleep", lambda seconds: pytest.fail("active delivery must not wait"))

    def call(method, params):
        calls.append(method)
        intent, = records(record)
        assert intent["event"] == ("send_intent" if command == "send" else "task_exit")
        if command == "run":
            assert intent["exit_code"] == 7
        if method in {"thread/read", "thread/resume"}:
            value = thread(status=initial_status if method == "thread/read" else "active")
            value["status"]["activeFlags"] = flags
            return {"thread": value}
        assert method == "thread/queue/add"
        assert params["clientUserMessageId"] == intent["client_message_id"]
        assert params["input"] == [{"type": "text", "text": intent["message"]}]
        return {"queuedSubmission": {"id": "own-q", "clientUserMessageId": intent["client_message_id"],
                                     "input": params["input"]}}

    monkeypatch.setattr(ding, "app_server", lambda path, **kwargs: server_calls(call))
    args = [command, THREAD_ID, "--socket", "/test.sock", "--message", "message"]
    if command == "run":
        args += ["--record", str(record), "--", "task"]
    assert ding.main(args) == (0 if command == "send" else 7)
    assert child_calls == ([] if command == "send" else [["task"]])
    intent, result = records(record)
    if command == "run":
        assert result["event"] == "notification"
        assert result["run_id"] == intent["run_id"]
    assert result["outcome"] == "queued_behind_active"
    assert result["error"] is None
    assert result["queued_submission_id"] == "own-q"
    assert result["turn_id"] is None
    assert result["turn_status"] is None
    assert result["client_message_id"] == intent["client_message_id"]
    assert calls == (["thread/read", "thread/resume"] if initial_status == "notLoaded" else ["thread/read"]) + [
        "thread/queue/add",
    ]
    assert "queued_behind_active" in capsys.readouterr().err


@pytest.mark.parametrize("reject", ["add", "history", "start"])
def test_known_rejection_preserves_acknowledged_queue(monkeypatch, reject):
    calls = []

    def call(method, params):
        calls.append(method)
        if method == "thread/read":
            return {"thread": thread()}
        if method == "thread/queue/add":
            if reject == "add":
                raise ding.AppServerError("message rejected")
            return {"queuedSubmission": {"id": "q", "clientUserMessageId": MESSAGE_ID,
                                         "input": params["input"]}}
        if method == "thread/turns/list":
            if reject == "history" and "thread/queue/add" in calls:
                raise ding.AppServerError("history unavailable")
            return {"data": []}
        if method == "thread/queue/start":
            raise ding.AppServerError("session became active")
        pytest.fail(method)

    monkeypatch.setattr(ding, "app_server", lambda path, **kwargs: server_calls(call))
    result = ding.deliver_message(THREAD_ID, "message", "/test.sock", MESSAGE_ID, timeout=0.01)
    assert result["outcome"] == ("failed" if reject == "add" else "queued")
    assert calls.count("thread/queue/add") == 1
    assert calls.count("thread/queue/start") <= 1


@pytest.mark.parametrize("turn_status,expected", [
    ("completed", "completed"), ("inProgress", "in_progress"), ("interrupted", "interrupted"),
    ("failed", "failed"), (None, "queued"), (None, "unknown"),
])
def test_delivery_cli_only_reads_exact_message(monkeypatch, tmp_path, capsys, turn_status, expected):
    record = tmp_path / "exit.jsonl"
    ding.append_jsonl(record, {"event": "task_exit", "thread_id": THREAD_ID, "message": "message",
                               "client_message_id": MESSAGE_ID, "exit_code": 0})
    ding.append_jsonl(record, {"event": "notification", "thread_id": THREAD_ID,
                               "client_message_id": MESSAGE_ID, "outcome": "unknown"})
    original = record.read_bytes()

    def call(method, params):
        assert params["threadId"] == THREAD_ID
        if method == "thread/turns/list":
            if "cursor" not in params:
                return {"data": [started_turn(OTHER_ID)], "nextCursor": "older"}
            return {"data": [started_turn(status=turn_status)] if turn_status else []}
        assert method == "thread/queue/list" and not turn_status
        if "cursor" not in params:
            return {"data": [], "nextCursor": "more"}
        return {"data": [{"id": "q", "clientUserMessageId": MESSAGE_ID if expected == "queued" else OTHER_ID,
                          "input": [{"type": "text", "text": "message"}]}]}

    monkeypatch.setattr(ding, "app_server", lambda path: server_calls(call))
    assert ding.main(["delivery", MESSAGE_ID, "--record", str(record), "--socket", "/mock"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["state"] == expected and result["client_message_id"] == MESSAGE_ID
    assert result.get("turn_id") == ("turn-1" if turn_status else None)
    assert record.read_bytes() == original


@pytest.mark.parametrize("state", ["failed", "superseded"])
def test_delivery_local_evidence(monkeypatch, capsys, state):
    record = ding.run_registry().with_name("sent.jsonl")
    record.parent.mkdir(parents=True, exist_ok=True)
    ding.append_jsonl(record, {"event": "send_result", "thread_id": THREAD_ID, "message": "message",
                               "client_message_id": MESSAGE_ID, "outcome": "failed" if state == "failed" else "unknown"})
    if state == "superseded":
        ding.append_jsonl(record, {"event": "superseded", "thread_id": THREAD_ID,
                                   "removed": [{"deleted": True, "client_message_id": MESSAGE_ID}]})
    monkeypatch.setattr(ding, "socket_for_thread", lambda *a: pytest.fail("unexpected network lookup"))
    assert ding.main(["delivery", MESSAGE_ID]) == 0
    assert json.loads(capsys.readouterr().out)["state"] == state
    assert ding.main(["delivery", OTHER_ID]) == 1


@pytest.mark.parametrize("observed", ["early", "late", "queued", "missing"])
def test_idle_send_becomes_active_checks_exact_message_without_start(monkeypatch, observed):
    calls = []
    reads = ["idle", "active"]
    submitted = [False]
    delays = []
    monkeypatch.setattr(ding.time, "sleep", delays.append)

    def call(method, params):
        calls.append((method, params))
        if method == "thread/read":
            return {"thread": thread(status=reads.pop(0))}
        if method == "thread/queue/add":
            submitted[0] = True
            return {"queuedSubmission": {"id": "own-q", "clientUserMessageId": MESSAGE_ID,
                                         "input": params["input"]}}
        if method == "thread/turns/list":
            visible = observed == "early" or (observed == "late" and delays)
            return {"data": [started_turn()] if visible and submitted[0] else []}
        if method == "thread/queue/list":
            item = {"id": "own-q", "clientUserMessageId": MESSAGE_ID, "input": [{"type": "text", "text": "message"}]}
            return {"data": [item] if observed == "queued" else []}
        pytest.fail(method)

    monkeypatch.setattr(ding, "app_server", lambda path, **kwargs: server_calls(call))
    result = ding.deliver_message(THREAD_ID, "message", "/test.sock", MESSAGE_ID, timeout=1)
    assert result["outcome"] == {"queued": "queued_behind_active", "missing": "accepted"}.get(observed, "started")
    if observed in ("early", "queued"):
        assert not delays
    assert result["error"] is None
    assert result["turn_id"] == ("turn-1" if observed in ("early", "late") else None)
    assert sum(method == "thread/queue/add" for method, _ in calls) == 1
    assert not any(method == "thread/queue/start" for method, _ in calls)


@pytest.mark.parametrize("field, value", [
    ("id", None), ("clientUserMessageId", OTHER_ID),
    ("input", [{"type": "text", "text": "different"}]),
])
@pytest.mark.parametrize("status", ["idle", "active"])
def test_invalid_submission_echo_never_starts_an_item(monkeypatch, field, value, status):
    calls = []

    def call(method, params):
        calls.append(method)
        if method == "thread/read":
            return {"thread": thread(status=status)}
        if method == "thread/queue/add":
            submission = {"id": "q", "clientUserMessageId": MESSAGE_ID, "input": params["input"]}
            submission[field] = value
            return {"queuedSubmission": submission}
        assert method == "thread/turns/list"
        return {"data": []}

    monkeypatch.setattr(ding, "app_server", lambda path, **kwargs: server_calls(call))
    result = ding.deliver_message(THREAD_ID, "message", "/test.sock", MESSAGE_ID, timeout=0.01)
    assert result["outcome"] == "unknown"
    assert calls.count("thread/queue/add") == 1
    assert "thread/queue/start" not in calls


def test_canonical_text_elements_echo_is_accepted(monkeypatch):
    def call(method, params):
        if method == "thread/read":
            return {"thread": thread()}
        if method == "thread/queue/add":
            return {"queuedSubmission": {"id": "q", "clientUserMessageId": MESSAGE_ID,
                                         "input": [{"type": "text", "text": "message", "text_elements": []}]}}
        if method == "thread/turns/list":
            return {"data": []}
        assert method == "thread/queue/start"
        turn = started_turn()
        turn["items"][0]["content"][0]["text_elements"] = []
        return {"turn": turn}

    monkeypatch.setattr(ding, "app_server", lambda path, **kwargs: server_calls(call))
    assert ding.deliver_message(THREAD_ID, "message", "/test.sock", MESSAGE_ID)["outcome"] == "started"


@pytest.mark.parametrize("field, value", [("id", ""), ("status", "unknown"), ("content", [])])
def test_invalid_own_turn_never_confirms_execution(monkeypatch, field, value):
    turn = started_turn()
    if field == "content":
        turn["items"][0][field] = value
    else:
        turn[field] = value
    delivery_server(monkeypatch, history=[turn])
    result = ding.deliver_message(THREAD_ID, "message", "/test.sock", MESSAGE_ID, timeout=0.01)
    assert result["outcome"] == "unknown"


@pytest.mark.parametrize("resumed", [thread(OTHER_ID), thread(status="notLoaded"), thread(status="systemError")])
def test_invalid_resume_never_delivers_message(monkeypatch, resumed):
    calls = []

    def call(method, params):
        calls.append(method)
        if method == "thread/read":
            return {"thread": thread(status="notLoaded")}
        assert method == "thread/resume"
        return {"thread": resumed}

    monkeypatch.setattr(ding, "app_server", lambda path, **kwargs: server_calls(call))
    assert ding.deliver_message(THREAD_ID, "message", "/test.sock", MESSAGE_ID)["outcome"] == "failed"
    assert calls == ["thread/read", "thread/resume"]


def test_history_confirmation_checks_all_pages_and_cursors():
    calls = []

    def call(method, params):
        assert method == "thread/turns/list"
        calls.append(params)
        if "cursor" not in params:
            return {"data": [started_turn(OTHER_ID)], "nextCursor": "older"}
        assert params["cursor"] == "older"
        return {"data": [started_turn(status="completed")]}

    assert ding.started_message(call, THREAD_ID, MESSAGE_ID, "message")["status"] == "completed"
    assert len(calls) == 2
    with pytest.raises(ValueError, match="pagination cursor"):
        ding.started_message(lambda *args: {"data": [], "nextCursor": "same"}, THREAD_ID, MESSAGE_ID, "message")


def test_delivery_rpc_uses_one_deadline_despite_notifications(monkeypatch):
    elapsed = [0]
    monkeypatch.setattr(ding.time, "monotonic", lambda: elapsed[0])
    ws = Connection([{"result": {}}, {"result": {}}])
    call = ding.initialize(ws, deadline=10)
    elapsed[0] = 11
    with pytest.raises(TimeoutError):
        call("thread/queue/add", {})
    assert [request["method"] for request in ws.requests] == ["initialize", "initialized"]


def test_confirmation_stops_at_presubmit_baseline_without_older_pages():
    calls = []
    baseline = started_turn(OTHER_ID)
    baseline["id"] = "before-submission"

    def call(method, params):
        calls.append(params)
        assert "cursor" not in params
        return {"data": [baseline], "nextCursor": "many-old-turns"}

    assert ding.started_message(call, THREAD_ID, MESSAGE_ID, "message",
                                after_turn_id="before-submission") is None
    assert ding.started_message(call, THREAD_ID, MESSAGE_ID, "message",
                                after_turn_id="before-submission") is None
    assert len(calls) == 2


@pytest.mark.parametrize("stage", ["status", "start"])
@pytest.mark.parametrize("invalid", [[], {}])
def test_malformed_delivery_status_preserves_task_exit(tmp_path, monkeypatch, stage, invalid):
    journal = tmp_path / "exit.jsonl"
    calls = []

    def call(method, params):
        calls.append(method)
        if method == "thread/read":
            return {"thread": thread(status=invalid if stage == "status" else "idle")}
        if method == "thread/turns/list":
            return {"data": []}
        if method == "thread/queue/add":
            return {"queuedSubmission": {"id": "own-item",
                "clientUserMessageId": params["clientUserMessageId"], "input": params["input"]}}
        assert method == "thread/queue/start"
        return {"turn": {"id": "own-turn", "status": invalid, "items": []}}

    monkeypatch.setattr(ding, "task_exit_code", lambda command, **kwargs: (7, None))
    monkeypatch.setattr(ding, "app_server", lambda path, **kwargs: server_calls(call))
    assert ding.main(["run", THREAD_ID, "--socket", "/test.sock", "--message", "message",
                      "--record", str(journal), "--", "task"]) == 7
    exit_event, notification = records(journal)
    assert exit_event["exit_code"] == 7
    assert notification["outcome"] == ("failed" if stage == "status" else "unknown")
    assert calls.count("thread/queue/add") == (0 if stage == "status" else 1)
    assert calls.count("thread/queue/start") == (0 if stage == "status" else 1)


@pytest.mark.parametrize("error", [None, "rejected", {}, {"code": -1}, {"code": True, "message": "bad"}])
def test_malformed_rpc_error_is_not_a_definite_rejection(error):
    call = ding.initialize(Connection([{"result": {}}, {"error": error}]))
    with pytest.raises(ValueError, match="Malformed App Server error") as exc:
        call("thread/queue/add", {})
    assert not isinstance(exc.value, ding.AppServerError)


def test_short_issue_target_outside_repository_explains_alternatives(monkeypatch):
    def missing():
        raise ValueError("gh failed: not a git repository")

    monkeypatch.setattr(ding, "github_repository", missing)
    with pytest.raises(ValueError, match=r"elsewhere use OWNER/REPO#42 or the issue URL"):
        ding.resolve_target("#42", None, None)


def test_run_registration_precedes_child_and_registration_failure_prevents_launch(tmp_path, monkeypatch):
    record = tmp_path / "record.jsonl"
    seen = []

    def child(command, **kwargs):
        run = ding.latest_runs()[THREAD_ID]
        assert run["record"] == str(record)
        assert run["pid"] == ding.os.getpid()
        assert kwargs["env"]["DING_RUN_ID"] == run["run_id"]
        assert ding.run_state(run) == "running"
        seen.append(run["run_id"])
        return 7, None

    monkeypatch.setattr(ding, "task_exit_code", child)
    monkeypatch.setattr(ding, "deliver_message", lambda *args, **kwargs: {"outcome": "started", "error": None})
    args = ["run", THREAD_ID, "--message", "done", "--record", str(record), "--socket", "/fake.sock", "--", "task"]
    assert ding.main(args) == 7
    assert {event["run_id"] for event in records(record)} == set(seen)
    registry = ding.run_registry()
    registry.unlink()
    registry.mkdir()
    assert ding.main(args) == 1
    assert len(seen) == 1


def test_run_lock_is_not_inherited_by_wrapped_process(tmp_path):
    with ding.registered_run(THREAD_ID, tmp_path / "record.jsonl") as run_id:
        script = (
            "import fcntl, os, sys\n"
            "if os.path.isdir('/proc/self/fd'):\n"
            "    for fd in os.listdir('/proc/self/fd'):\n"
            "        try: target = os.readlink('/proc/self/fd/' + fd)\n"
            "        except OSError: continue\n"
            "        assert sys.argv[1] not in target, target\n"
            "else:\n"
            "    for fd in os.listdir('/dev/fd'):\n"
            "        try: raw = fcntl.fcntl(int(fd), fcntl.F_GETPATH, b'\\0' * 1024)\n"
            "        except OSError: continue\n"
            "        target = raw.split(b'\\0', 1)[0].decode('utf-8', 'replace')\n"
            "        assert sys.argv[1] not in target, target\n"
        )
        result = subprocess.run([ding.sys.executable, "-c", script, run_id],
                                capture_output=True, text=True, close_fds=False, timeout=5)
        assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("offline", [False, True])
def test_board_reports_unloaded_lost_runs_without_mutation(tmp_path, monkeypatch, capsys, offline):
    with ding.registered_run(THREAD_ID, tmp_path / "missing.jsonl"):
        pass
    calls = []

    def call(method, params):
        calls.append(method)
        if method == "thread/loaded/list":
            return {"data": []}
        if method == "thread/read":
            return {"thread": thread(cwd=str(tmp_path), status="notLoaded")}
        if method == "thread/turns/list":
            return {"data": []}
        pytest.fail(method)

    def server(path):
        if offline:
            raise OSError("offline")
        return server_calls(call)

    monkeypatch.setattr(ding, "app_server", server)
    monkeypatch.setattr(ding, "repository_roots", lambda: [tmp_path, Path.cwd()])
    monkeypatch.setattr(ding, "issue_map", lambda: {})
    assert ding.main(["board", "--socket", "/fake.sock"]) == 0
    captured = capsys.readouterr()
    header, row = captured.out.splitlines()
    assert header.split("\t") == ["NAME", "CWD", "STATUS", "ISSUE", "HEAD", "RUN"]
    assert row.split("\t")[2] == ("unavailable" if offline else "notLoaded")
    assert row.split("\t")[-1] == "lost"
    assert calls == ([] if offline else ["thread/loaded/list", "thread/read", "thread/turns/list"])


def test_board_latest_run_is_selected_before_scope_and_metadata_cwd_controls_scope(tmp_path, monkeypatch, capsys):
    with ding.registered_run(THREAD_ID, tmp_path / "old.jsonl"):
        pass
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.chdir(outside)
    with ding.registered_run(THREAD_ID, tmp_path / "latest.jsonl"):
        pass
    with ding.registered_run(OTHER_ID, tmp_path / "outside.jsonl"):
        pass
    root = tmp_path / "repo"
    calls = []

    def call(method, params):
        calls.append((method, params))
        if method in {"thread/loaded/list", "thread/list"}:
            return {"data": []}
        if method == "thread/read":
            return {"thread": thread(params["threadId"], cwd=str(root) if params["threadId"] == THREAD_ID
                                     else str(outside), status="notLoaded")}
        if method == "thread/turns/list":
            return {"data": []}
        pytest.fail(method)

    monkeypatch.setattr(ding, "app_server", lambda path: server_calls(call))
    monkeypatch.setattr(ding, "repository_roots", lambda: [root])
    monkeypatch.setattr(ding, "issue_map", lambda: {})
    assert ding.main(["board", "--socket", "/fake.sock"]) == 0
    assert len(capsys.readouterr().out.splitlines()) == 2
    assert len([item for item in calls if item[0] == "thread/read"]) == 2
    assert ding.main(["board", "--all", "--socket", "/fake.sock"]) == 0
    assert len(capsys.readouterr().out.splitlines()) == 3


def test_registered_runs_do_not_hide_malformed_app_server_metadata(tmp_path, monkeypatch, capsys):
    with ding.registered_run(THREAD_ID, tmp_path / "record.jsonl"):
        pass

    def call(method, params):
        if method == "thread/loaded/list":
            return {"data": []}
        return {"thread": {"id": THREAD_ID, "cwd": 1}}

    monkeypatch.setattr(ding, "app_server", lambda path: server_calls(call))
    monkeypatch.setattr(ding, "repository_roots", lambda: [tmp_path])
    assert ding.main(["board", "--socket", "/fake.sock"]) == 1
    captured = capsys.readouterr()
    assert not captured.out
    assert "Malformed App Server thread metadata" in captured.err


@pytest.mark.parametrize("all_threads", [False, True])
def test_board_initial_listing_transport_failure_uses_registered_runs(tmp_path, monkeypatch, capsys, all_threads):
    with ding.registered_run(THREAD_ID, tmp_path / "missing.jsonl"):
        pass
    calls = []

    def call(method, params):
        calls.append(method)
        raise OSError("connection lost")

    monkeypatch.setattr(ding, "app_server", lambda path: server_calls(call))
    monkeypatch.setattr(ding, "repository_roots", lambda: [Path.cwd()])
    monkeypatch.setattr(ding, "issue_map", lambda: {})
    assert ding.main(["board", "--socket", "/fake.sock", *(["--all"] if all_threads else [])]) == 0
    captured = capsys.readouterr()
    row = captured.out.splitlines()[1].split("\t")
    assert row == [THREAD_ID, str(Path.cwd()), "unavailable", "", "", "lost"]
    assert calls == ["thread/list" if all_threads else "thread/loaded/list"]
    assert "App Server unavailable: connection lost" in captured.err


@pytest.mark.parametrize("reply", [{"result": None}, {"error": "bad"}, "not JSON"])
def test_board_registry_does_not_hide_malformed_initialize(tmp_path, sock_dir, monkeypatch, capsys, reply):
    websocket = pytest.importorskip("websocket")
    with ding.registered_run(THREAD_ID, tmp_path / "missing.jsonl"):
        pass
    ws = Connection([reply])
    monkeypatch.setattr(websocket, "create_connection", lambda *args, **kwargs: ws)
    path = str(sock_dir / "server")
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(path)
        server.listen(1)
        assert ding.main(["board", "--all", "--socket", path]) == 1
    captured = capsys.readouterr()
    assert not captured.out
    assert captured.err
    assert "App Server unavailable" not in captured.err
    assert ws.closed


@pytest.mark.parametrize("stage", ["connect", "listing"])
@pytest.mark.parametrize("all_threads", [False, True])
@pytest.mark.parametrize("failure", ["exception", "empty"])
def test_board_websocket_transport_failure_uses_registered_runs(tmp_path, sock_dir, monkeypatch, capsys, stage, all_threads, failure):
    websocket = pytest.importorskip("websocket")
    with ding.registered_run(THREAD_ID, tmp_path / "missing.jsonl"):
        pass
    ws = Connection([{"result": {}}])
    recv = ws.recv

    def disconnected_recv():
        if stage == "listing" and ws.requests[-1]["method"] == "initialize":
            return recv()
        if failure == "empty":
            return ""
        raise websocket.WebSocketConnectionClosedException("connection lost")

    def connect(*args, **kwargs):
        if stage == "connect" and failure == "exception":
            raise websocket.WebSocketConnectionClosedException("connection lost")
        return ws

    monkeypatch.setattr(ws, "recv", disconnected_recv)
    monkeypatch.setattr(websocket, "create_connection", connect)
    monkeypatch.setattr(ding, "repository_roots", lambda: [Path.cwd()])
    monkeypatch.setattr(ding, "issue_map", lambda: {})
    path = str(sock_dir / "server")
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(path)
        server.listen(1)
        assert ding.main(["board", "--socket", path, *(["--all"] if all_threads else [])]) == 0
    captured = capsys.readouterr()
    assert captured.out.splitlines()[1].split("\t") == [THREAD_ID, str(Path.cwd()), "unavailable", "", "", "lost"]
    detail = "connection lost" if failure == "exception" else "App Server closed the connection before replying."
    assert f"App Server unavailable: {detail}" in captured.err
    assert ws.closed == (stage == "listing" or failure == "empty")


@pytest.mark.parametrize("all_threads", [False, True])
def test_board_registry_does_not_hide_malformed_initial_listing(tmp_path, monkeypatch, capsys, all_threads):
    with ding.registered_run(THREAD_ID, tmp_path / "missing.jsonl"):
        pass
    monkeypatch.setattr(ding, "app_server", lambda path: server_calls(lambda *args: {"data": None}))
    monkeypatch.setattr(ding, "repository_roots", lambda: [Path.cwd()])
    assert ding.main(["board", "--socket", "/fake.sock", *(["--all"] if all_threads else [])]) == 1
    captured = capsys.readouterr()
    assert not captured.out
    assert "Malformed App Server" in captured.err


def test_board_registry_survives_socket_discovery_failure(tmp_path, monkeypatch, capsys):
    with ding.registered_run(THREAD_ID, tmp_path / "missing.jsonl"):
        pass

    def missing_socket(directory):
        raise ValueError("no App Server socket")

    monkeypatch.setattr(ding, "discover_socket", missing_socket)
    monkeypatch.setattr(ding, "issue_map", lambda: {})
    assert ding.main(["board", "--all"]) == 0
    captured = capsys.readouterr()
    assert captured.out.splitlines()[1].split("\t")[2] == "unavailable"
    assert "App Server unavailable: no App Server socket" in captured.err


def executor_comment(text, session=THREAD_ID, created="2026-10-12T10:00:00Z"):
    return {"body": text + f"\n\nCodex session: {session}", "createdAt": created}


STATUS_BLOCK = "Status: done\nWaiting on: none\nKey numbers: 12/12\nNext: merge"
FIELDS = ding.status_fields(ding.STATUS_FIELDS)


def test_executor_comments_select_latest_own_across_tickets_with_last_owner_authoritative(monkeypatch):
    calls = []
    comments = {
        186: [executor_comment(STATUS_BLOCK, created="2026-10-12T11:00:00Z"),
              executor_comment(STATUS_BLOCK + f"\nCodex owner: {THREAD_ID}\nCodex owner: {OTHER_ID}",
                               created="2026-10-12T12:00:00Z"),
              executor_comment("Status: old\nWaiting on: none\nKey numbers: 1\nNext: check", created="2026-10-11T10:00:00Z")],
        193: [executor_comment("\r\n  " + STATUS_BLOCK.replace("done", "running").replace("\n", "\r\n"),
                               created="2026-10-12T11:30:00Z")],
    }

    def gh(arguments):
        calls.append(arguments)
        assert arguments[:2] == ["issue", "view"]
        assert arguments[3:] == ["--repo", "owner/repo", "--json", "comments"]
        return {"comments": comments[int(arguments[2])]}

    monkeypatch.setattr(ding, "github_repository", lambda: "owner/repo")
    monkeypatch.setattr(ding, "gh_json", gh)
    heads = ding.executor_comment_heads({THREAD_ID: {186, 193}, OTHER_ID: {186}}, FIELDS)
    assert heads == {THREAD_ID: STATUS_BLOCK.replace("done", "running").replace("\n", " "),
                     OTHER_ID: STATUS_BLOCK.replace("\n", " ")}
    assert sorted(int(arguments[2]) for arguments in calls) == [186, 193]


@pytest.mark.parametrize("latest", ["Details only", "Status: done\nWaiting on: none\n\nKey numbers: 1\nNext: check",
                                    "Status: \nWaiting on: none\nKey numbers: 1\nNext: check"])
def test_latest_own_comment_without_complete_block_never_uses_stale_status(monkeypatch, latest):
    comments = [executor_comment(STATUS_BLOCK, created="2026-10-11T10:00:00Z"),
                executor_comment(latest), executor_comment(STATUS_BLOCK, session=OTHER_ID)]
    monkeypatch.setattr(ding, "github_repository", lambda: "owner/repo")
    monkeypatch.setattr(ding, "gh_json", lambda arguments: {"comments": comments})
    assert ding.executor_comment_heads({THREAD_ID: {186}}, FIELDS) == {}


def test_bad_own_comment_timestamp_falls_back_instead_of_showing_older_status(monkeypatch, capsys):
    comments = [executor_comment(STATUS_BLOCK), executor_comment(STATUS_BLOCK, created="invalid")]
    monkeypatch.setattr(ding, "github_repository", lambda: "owner/repo")
    monkeypatch.setattr(ding, "gh_json", lambda arguments: {"comments": comments})
    assert ding.executor_comment_heads({THREAD_ID: {186}}, FIELDS) == {}
    assert "invalid executor comment timestamp" in capsys.readouterr().err


@pytest.mark.parametrize("status", [False, True])
def test_board_status_option_replaces_head_and_default_never_fetches_comments(monkeypatch, capsys, status):
    calls = []

    def call(method, params):
        if method == "thread/list":
            return {"data": [thread()]}
        assert method == "thread/turns/list"
        return {"data": [{"items": [final("Final fallback")]}]}

    def gh(arguments):
        calls.append(arguments)
        return {"comments": [executor_comment(STATUS_BLOCK)]}

    monkeypatch.setattr(ding, "app_server", lambda path: server_calls(call))
    monkeypatch.setattr(ding, "issue_map", lambda: {THREAD_ID: {186}})
    monkeypatch.setattr(ding, "github_repository", lambda: "owner/repo")
    monkeypatch.setattr(ding, "gh_json", gh)
    assert ding.main(["board", "--all", "--socket", "/fake.sock", *(["--status"] if status else [])]) == 0
    row = capsys.readouterr().out.splitlines()[1].split("\t")
    assert row[4] == (STATUS_BLOCK.replace("\n", " ") if status else "Final fallback")
    assert len(calls) == int(status)


@pytest.mark.parametrize("option, env", [(["--status-fields", " 状态,在等 ,关键数字,下一步"], None),
                                         ([], "状态,在等,关键数字,下一步")])
def test_board_status_fields_come_from_option_or_environment(monkeypatch, capsys, option, env):
    block = "状态: 完成\n在等: 无\n关键数字: 12/12\n下一步: 合并"

    def call(method, params):
        if method == "thread/list":
            return {"data": [thread()]}
        return {"data": [{"items": [final("Final fallback")]}]}

    if env is None:
        monkeypatch.delenv("DING_STATUS_FIELDS", raising=False)
    else:
        monkeypatch.setenv("DING_STATUS_FIELDS", env)
    monkeypatch.setattr(ding, "app_server", lambda path: server_calls(call))
    monkeypatch.setattr(ding, "issue_map", lambda: {THREAD_ID: {186}})
    monkeypatch.setattr(ding, "github_repository", lambda: "owner/repo")
    monkeypatch.setattr(ding, "gh_json", lambda arguments: {"comments": [executor_comment(block)]})
    assert ding.main(["board", "--all", "--socket", "/fake.sock", "--status", *option]) == 0
    assert capsys.readouterr().out.splitlines()[1].split("\t")[4] == block.replace("\n", " ")


def test_status_fields_are_literal_and_need_a_full_match(monkeypatch):
    monkeypatch.setattr(ding, "github_repository", lambda: "owner/repo")
    monkeypatch.setattr(ding, "gh_json", lambda arguments: {"comments": [executor_comment("Xa: 1\nb: 2\nc: 3")]})
    assert ding.executor_comment_heads({THREAD_ID: {186}}, (".a", "b")) == {}
    assert ding.executor_comment_heads({THREAD_ID: {186}}, ("Xa", "b")) == {THREAD_ID: "Xa: 1 b: 2"}


@pytest.mark.parametrize("value", ["", "Status,,Next", "Status, "])
def test_empty_status_fields_are_rejected(capsys, value):
    with pytest.raises(SystemExit) as exc:
        ding.main(["board", "--status", "--status-fields", value])
    assert exc.value.code == 2
    assert "comma-separated nonempty field names" in capsys.readouterr().err


@pytest.mark.parametrize("failure", [ValueError("bad JSON"), FileNotFoundError("gh"),
                                      subprocess.TimeoutExpired(["gh"], 60), {"comments": "bad"}])
def test_executor_comment_failures_warn_and_fall_back(monkeypatch, capsys, failure):
    def gh(arguments):
        if isinstance(failure, Exception):
            raise failure
        return failure

    monkeypatch.setattr(ding, "github_repository", lambda: "owner/repo")
    monkeypatch.setattr(ding, "gh_json", gh)
    assert ding.executor_comment_heads({THREAD_ID: {186}}, FIELDS) == {}
    assert "executor comment lookup failed for #186" in capsys.readouterr().err


def test_executor_comment_calls_are_deduplicated_and_bounded(monkeypatch):
    import threading
    import time

    active, peak, calls = 0, 0, []
    lock = threading.Lock()

    def gh(arguments):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
            calls.append(int(arguments[2]))
        time.sleep(0.02)
        with lock:
            active -= 1
        return {"comments": []}

    monkeypatch.setattr(ding, "github_repository", lambda: "owner/repo")
    monkeypatch.setattr(ding, "gh_json", gh)
    assert ding.executor_comment_heads({THREAD_ID: set(range(1, 10)), OTHER_ID: {1, 2}}, FIELDS) == {}
    assert sorted(calls) == list(range(1, 10))
    assert 2 <= peak <= 4


def test_comment_failure_on_one_ticket_does_not_show_stale_other_ticket_status(monkeypatch, capsys):
    def gh(arguments):
        if arguments[2] == "193":
            raise OSError("offline")
        return {"comments": [executor_comment(STATUS_BLOCK)]}

    monkeypatch.setattr(ding, "github_repository", lambda: "owner/repo")
    monkeypatch.setattr(ding, "gh_json", gh)
    assert ding.executor_comment_heads({THREAD_ID: {186, 193}, OTHER_ID: {186}}, FIELDS) == {}
    assert "executor comment lookup failed for #193" in capsys.readouterr().err


def test_board_shows_notification_failure_from_matching_record(tmp_path, monkeypatch, capsys):
    record = tmp_path / "record.jsonl"
    with ding.registered_run(THREAD_ID, record) as run_id:
        ding.append_jsonl(record, {"event": "task_exit", "run_id": run_id,
                                  "thread_id": THREAD_ID, "exit_code": 0})
        ding.append_jsonl(record, {"event": "notification", "run_id": run_id,
                                  "thread_id": THREAD_ID, "outcome": "queue_failed"})

    def call(method, params):
        if method == "thread/list":
            return {"data": [thread(cwd=str(tmp_path))]}
        assert method == "thread/turns/list"
        return {"data": []}

    monkeypatch.setattr(ding, "app_server", lambda path: server_calls(call))
    monkeypatch.setattr(ding, "issue_map", lambda: {})
    assert ding.main(["board", "--all", "--socket", "/fake.sock"]) == 0
    assert capsys.readouterr().out.splitlines()[1].split("\t")[-1] == "notify_failed"


@pytest.fixture
def fake_tmux(monkeypatch):
    from dkitchen import config
    monkeypatch.setattr(config, "repository_root", lambda cwd=None: cwd or Path.cwd())
    calls = []
    monkeypatch.setattr(ding.shutil, "which", lambda name: "/fake/bin/tmux" if name == "tmux" else None)
    monkeypatch.setattr(ding.subprocess, "run", lambda argv, **kwargs:
                        calls.append((argv, kwargs)) or SimpleNamespace(returncode=0, stdout="", stderr=""))
    return calls


@pytest.mark.parametrize("explicit", [False, True])
@pytest.mark.parametrize("status", ["active", "notLoaded"])
def test_launch_rejects_codex_subagent_before_preflight(monkeypatch, fake_tmux, capsys, explicit, status):
    monkeypatch.setenv("CODEX_THREAD_ID", THREAD_ID)
    monkeypatch.setattr(ding, "daemon_socket", lambda: "/default")
    monkeypatch.setattr(ding, "launch_preflight", lambda *a: pytest.fail("must not run preflight"))
    calls = []

    def server(path):
        def call(method, params):
            calls.append((path, method, params))
            return {"thread": {**thread(status=status), "agentPath": None,
                               "source": {"subAgent": {"thread_spawn": {"parent_thread_id": OTHER_ID}}}}}
        return server_calls(call)

    monkeypatch.setattr(ding, "app_server", server)
    options = ["--socket", "/custom"] if explicit else []
    assert ding.main(["launch", "job", *options, "--", "task"]) == 1
    assert calls == [("/custom" if explicit else "/default", "thread/read",
                      {"threadId": THREAD_ID, "includeTurns": False})]
    assert not fake_tmux and not launch_records_dir().exists()
    assert "parent session" in capsys.readouterr().err


@pytest.mark.parametrize("source", [
    "vscode", None, {"subAgent": "review"}, {"subAgent": {"thread_spawn": {"depth": 1}}},
    {"subAgent": {"thread_spawn": {"parent_thread_id": " "}}},
    {"subAgent": {"thread_spawn": {"parent_thread_id": 42}}},
])
def test_launch_needs_positive_subagent_identity(monkeypatch, fake_tmux, source):
    monkeypatch.setenv("CODEX_THREAD_ID", THREAD_ID)
    data = {**thread(), "source": source, "agentPath": "/root/example"}
    monkeypatch.setattr(ding, "app_server", lambda path: server_calls(lambda *a: {"thread": data}))
    assert ding.main(["launch", "job", "--socket", "/custom", "--", "task"]) == 0
    assert "--socket /custom" in fake_tmux[0][0][-1]


@pytest.mark.parametrize("identity", ["CLAUDE_CODE_SESSION_ID", "ANTIGRAVITY_CONVERSATION_ID"])
def test_inbox_launch_skips_codex_identity_check(monkeypatch, fake_tmux, identity):
    monkeypatch.setenv(identity, THREAD_ID)
    monkeypatch.setattr(ding, "codex_launch_socket", lambda *a: pytest.fail("unexpected Codex lookup"))
    assert ding.main(["launch", "job", "--", "task"]) == 0
    assert len(fake_tmux) == 1


@pytest.mark.parametrize("change", ["new-peer", "restart", "unloaded", "lost-ack"])
def test_launch_rechecks_original_thread_before_waking(tmp_path, monkeypatch, fake_tmux, change):
    monkeypatch.setenv("CODEX_THREAD_ID", THREAD_ID)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "custom"))
    monkeypatch.setattr(ding, "daemon_socket", lambda: "/original")
    monkeypatch.setattr(ding, "task_exit_code", lambda *a, **kw: (0, None))
    status = "active"

    def server(path):
        assert path == "/original"
        if status == "gone":
            raise FileNotFoundError(path)
        return server_calls(lambda method, params: {"thread": thread(status=status)})

    monkeypatch.setattr(ding, "app_server", server)
    record = tmp_path / "record.jsonl"
    assert ding.main(["launch", "job", "--record", str(record), "--", "task"]) == 0
    argv = fake_tmux[0][0]
    assert f"CODEX_HOME={tmp_path / 'custom'}" in argv
    inner = shlex.split(argv[-1].split(" && exec ", 1)[1])
    assert inner[inner.index("--launch-socket") + 1] == "/original"
    if change in {"restart", "unloaded"}:
        status = "gone" if change == "restart" else "notLoaded"
        monkeypatch.setattr(ding, "daemon_socket", lambda: "/replacement")
        expected = "/replacement"
    else:
        status = "idle"
        monkeypatch.setattr(ding, "daemon_socket", lambda: pytest.fail("origin still owns the thread"))
        expected = "/original"
    sent = []

    def deliver(tid, message, path, client_id):
        sent.append((tid, path))
        return {"outcome": "unknown" if change == "lost-ack" else "started"}

    monkeypatch.setattr(ding, "deliver_message", deliver)
    assert ding.main(inner[2:]) == 0
    assert sent == [(THREAD_ID, expected)]
    assert records(record)[-1]["outcome"] == ("unknown" if change == "lost-ack" else "started")


def test_launch_captures_caller_session_environment_command_and_paths(tmp_path, monkeypatch, fake_tmux, capsys):
    cwd = tmp_path / "caller cwd;"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    monkeypatch.setenv("CODEX_THREAD_ID", THREAD_ID.upper())
    monkeypatch.setenv("PATH", "/caller/bin;")
    monkeypatch.setenv("HOME", "/caller/home;")
    monkeypatch.setenv("XDG_STATE_HOME", "caller-state;")
    monkeypatch.delenv("PYTHONPATH", raising=False)
    monkeypatch.setattr(ding.sys, "executable", "/venv/bin/python")
    command = ["python", "task.py", "", "two words", "'quoted'", "$(touch sentinel)", "`command`", "a\nb", ";"]
    assert ding.main(["launch", "CPU_193", "--record", "exit.jsonl", "--socket", "socket.sock",
                      "--message", "状态: done\nnext", "--from", "coordinator", "--", *command]) == 0
    argv, options = fake_tmux[0]
    assert argv[:7] == ["/fake/bin/tmux", "new-session", "-d", "-s", "ding-CPU_193", "-n", "CPU_193"]
    assert argv[argv.index("-c") + 1] == str(cwd)[:-1] + r"\;"
    forwarded = [argv[index + 1] for index, value in enumerate(argv) if value == "-e"]
    assert forwarded == [f"CODEX_THREAD_ID={THREAD_ID}", r"PATH=/caller/bin\;",
                         r"HOME=/caller/home\;", "XDG_STATE_HOME=" + str(cwd / "caller-state") + r"\;",
                         "PYTHONPATH="]
    assert argv[-3:-1] == ["/bin/sh", "-c"]
    assert "remain-on-exit" not in argv[-1]
    pipe = shlex.split(argv[-1].split(" && exec ", 1)[0])
    assert pipe[:5] == ["/fake/bin/tmux", "pipe-pane", "-o", "-t", "$TMUX_PANE"]
    log = cwd / "caller-state;" / "ding/launch-records" / shlex.split(pipe[5])[2].rsplit("/", 1)[1]
    assert shlex.split(pipe[5]) == ["cat", ">>", str(log)]
    assert ding.LAUNCH_LOG.fullmatch(log.name)["name"] == "CPU_193"
    assert log.read_bytes() == b"" and stat.S_IMODE(log.stat().st_mode) == 0o600
    inner = shlex.split(argv[-1].split(" && exec ", 1)[1])
    assert inner[:4] == ["/venv/bin/python", str(Path(ding.__file__).resolve()), "run", THREAD_ID]
    assert inner[inner.index("--record") + 1] == str(cwd / "exit.jsonl")
    assert inner[inner.index("--socket") + 1] == str(cwd / "socket.sock")
    assert inner[inner.index("--") + 1:] == command
    message_path = Path(inner[inner.index("--message-file") + 1])
    assert message_path.read_text() == "[from coordinator]\n状态: done\nnext"
    assert stat.S_IMODE(message_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(message_path.parent.stat().st_mode) == 0o700
    assert "状态: done" not in argv[-1]
    assert "shell" not in options
    assert "created ding-CPU_193/CPU_193" in capsys.readouterr().out


@pytest.mark.parametrize("source,text", [("stdin", "-"), ("file", "line one\nline two\n"), ("default", None)])
def test_launch_materializes_message_once_and_defaults_to_unique_records(tmp_path, monkeypatch, fake_tmux, source, text):
    monkeypatch.setenv("CODEX_THREAD_ID", THREAD_ID)
    arguments = []
    if source == "stdin":
        monkeypatch.setattr(ding.sys, "stdin", io.StringIO(text))
        arguments = ["--message", "-"]
    elif source == "file":
        source_path = tmp_path / "message.txt"
        source_path.write_text(text)
        arguments = ["--message-file", str(source_path)]
    for _ in range(2):
        if source == "stdin":
            monkeypatch.setattr(ding.sys, "stdin", io.StringIO(text))
        assert ding.main(["launch", "job", *arguments, "--", "task"]) == 0
    records_seen = []
    for argv, _ in fake_tmux:
        inner = shlex.split(argv[-1].split(" && exec ", 1)[1])
        record = Path(inner[inner.index("--record") + 1])
        records_seen.append(record)
        materialized = Path(inner[inner.index("--message-file") + 1])
        log = record.parent / f"job-{record.stem}.log"
        assert log.exists()
        assert materialized.read_text() == (f"Task job exited; log: {log}; record: {record}" if text is None else text)
        assert record.is_absolute()
        assert record.parent == ding.run_registry().parent / "launch-records"
        assert materialized.stem.removesuffix(".message") == record.stem
        assert "--from" not in inner
    assert records_seen[0] != records_seen[1]


@pytest.mark.parametrize("thread_id,name,missing_tmux,error", [
    (None, "job", False, "CODEX_THREAD_ID"), ("invalid", "job", False, "CODEX_THREAD_ID"),
    (THREAD_ID, "-bad", False, "launch name"), (THREAD_ID, "a;b", False, "launch name"),
    (THREAD_ID, "a" * 65, False, "launch name"), (THREAD_ID, "job", True, "tmux executable"),
])
def test_launch_refuses_invalid_boundary_before_tmux(tmp_path, monkeypatch, fake_tmux, capsys,
                                                   thread_id, name, missing_tmux, error):
    if thread_id is None:
        monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    else:
        monkeypatch.setenv("CODEX_THREAD_ID", thread_id)
    if missing_tmux:
        monkeypatch.setattr(ding.shutil, "which", lambda name: None)
    args = ["launch", name, "--", "task"] if name != "-bad" else ["launch", "--", name]
    if name == "-bad":
        with pytest.raises(SystemExit):
            ding.main(args)
        assert fake_tmux == []
        return
    assert ding.main(args) == 1
    assert error in capsys.readouterr().err
    assert fake_tmux == []
    assert not (ding.run_registry().parent / "launch-records").exists()


@pytest.mark.parametrize("arguments", [["launch", "job"], ["launch", "job", "--"],
                                      ["launch", "job", "--issue", "193", "--", "task"]])
def test_launch_requires_task_and_does_not_accept_issue_override(monkeypatch, fake_tmux, arguments):
    monkeypatch.setenv("CODEX_THREAD_ID", THREAD_ID)
    with pytest.raises(SystemExit):
        ding.main(arguments)
    assert fake_tmux == []


def test_launch_collision_does_not_retry_or_modify_tmux(monkeypatch, fake_tmux, capsys):
    monkeypatch.setenv("CODEX_THREAD_ID", THREAD_ID)
    calls = []
    monkeypatch.setattr(ding.subprocess, "run", lambda argv, **kwargs:
                        calls.append(argv) or SimpleNamespace(returncode=1, stderr="duplicate session: ding-job"))
    assert ding.main(["launch", "job", "--", "task"]) == 1
    assert len(calls) == 1
    assert calls[0][1] == "new-session"
    assert "duplicate session" in capsys.readouterr().err


def launch_logs(directory, names, age_days):
    directory.mkdir(parents=True, exist_ok=True)
    paths = []
    for name in names:
        path = directory / f"{name}-{ding.uuid4()}.log"
        path.write_text("output")
        stamp = ding.time.time() - age_days * 86400
        ding.os.utime(path, (stamp, stamp))
        paths.append(path)
    return paths


def test_prune_launch_logs_keeps_fresh_open_and_foreign_files(tmp_path, monkeypatch):
    directory = tmp_path / "launch-records"
    old_done, old_open = launch_logs(directory, ["done", "still-open"], 20)
    (fresh,) = launch_logs(directory, ["fresh"], 1)
    foreign = directory / "notes.log"
    foreign.write_text("x")
    ding.os.utime(foreign, (0, 0))
    record = directory / f"{ding.uuid4()}.jsonl"
    record.write_text("{}")
    ding.os.utime(record, (0, 0))
    calls = []
    monkeypatch.setattr(ding.subprocess, "run", lambda argv, **kwargs: calls.append(argv) or SimpleNamespace(
        returncode=0, stdout="cloudflare_ssh\nding-still-open\n", stderr=""))
    ding.prune_launch_logs(directory, 14, "/fake/bin/tmux")
    assert calls == [["/fake/bin/tmux", "list-sessions", "-F", "#{session_name}"]]
    assert not old_done.exists()
    assert old_open.exists() and fresh.exists() and foreign.exists() and record.exists()


def test_prune_launch_logs_without_a_tmux_server_deletes_old_logs(tmp_path, monkeypatch):
    (old,) = launch_logs(tmp_path, ["done"], 20)
    monkeypatch.setattr(ding.subprocess, "run", lambda argv, **kwargs: SimpleNamespace(
        returncode=1, stdout="", stderr="no server running on /tmp/tmux-0/default"))
    ding.prune_launch_logs(tmp_path, 14, "/fake/bin/tmux")
    assert not old.exists()


@pytest.mark.parametrize("outcome", ["error", "timeout"])
def test_prune_launch_logs_keeps_everything_when_tmux_cannot_answer(tmp_path, monkeypatch, capsys, outcome):
    (old,) = launch_logs(tmp_path, ["done"], 20)

    def run(argv, **kwargs):
        if outcome == "timeout":
            raise subprocess.TimeoutExpired(argv, 10)
        return SimpleNamespace(returncode=1, stdout="", stderr="permission denied")

    monkeypatch.setattr(ding.subprocess, "run", run)
    ding.prune_launch_logs(tmp_path, 14, "/fake/bin/tmux")
    assert old.exists()
    assert "launch logs not pruned" in capsys.readouterr().err


@pytest.mark.parametrize("keep_days,age", [(0, 1000), (14, 1)])
def test_prune_launch_logs_asks_tmux_only_when_a_log_is_due(tmp_path, monkeypatch, keep_days, age):
    (log,) = launch_logs(tmp_path, ["done"], age)
    monkeypatch.setattr(ding.subprocess, "run", lambda argv, **kwargs: pytest.fail("tmux was asked"))
    ding.prune_launch_logs(tmp_path, keep_days, "/fake/bin/tmux")
    assert log.exists()


def test_launch_prunes_old_logs_with_configured_keep_days(tmp_path, monkeypatch, fake_tmux):
    monkeypatch.setenv("CODEX_THREAD_ID", THREAD_ID)
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".dkitchen.toml").write_text("[launch]\nkeep_days = 30\n")
    directory = ding.run_registry().parent / "launch-records"
    (recent,) = launch_logs(directory, ["recent"], 20)
    (old,) = launch_logs(directory, ["old"], 40)
    assert ding.main(["launch", "job", "--", "task"]) == 0
    assert [argv[1] for argv, _ in fake_tmux] == ["list-sessions", "new-session"]
    assert recent.exists() and not old.exists()


def audit_process(pid, ppid=1, argv=None, age=1000, cpu=50, uid=None, state="S"):
    return {"pid": pid, "ppid": ppid, "argv": argv or ["python", "train.py"],
            "age": age, "cpu": cpu, "uid": ding.os.geteuid() if uid is None else uid, "state": state}


@pytest.mark.parametrize("argv", [
    ["/venv/bin/ding", "run", THREAD_ID, "--", "task"],
    ["codex-session", "run", THREAD_ID], ["python3.11", "/repo/src/ding.py", "run", THREAD_ID],
    ["python", "-u", "-m", "ding", "run", THREAD_ID],
    ["python", "-mding", "run", THREAD_ID], ["python", "-umding", "run", THREAD_ID],
    ["python", "-uB", "-Wignore", "/venv/bin/ding", "run", THREAD_ID],
    ["python", "-S", "/repo/src/ding.py", "run", THREAD_ID],
    ["python", "-x", "/repo/src/ding.py", "run", THREAD_ID],
    ["python", "-X", "dev", "/venv/bin/codex-session", "run", THREAD_ID],
])
def test_audit_recognizes_current_and_old_wrappers_without_marker(argv, tmp_path):
    processes = {1: audit_process(1, ppid=0, age=1, cpu=0),
                 10: audit_process(10, argv=argv), 11: audit_process(11, ppid=10)}
    assert ding.unwrapped_processes(processes, {}, min_age=600, min_cpu=10, proc=tmp_path) == []


@pytest.mark.parametrize("argv", [
    ["python", "-c", "print('ding run')"], ["python", "train.py", "ding", "run", THREAD_ID],
    ["ding", "launch", "run"], ["echo", "ding", "run"], ["python", "-m", "task", "ding", "run"],
])
def test_audit_does_not_trust_substrings_or_unrelated_actions(argv):
    assert ding.is_run_wrapper(argv) is False


@pytest.mark.parametrize("prefix", [
    ["python", "-c", "print(123)"], ["python", "-cprint(123)"],
    ["python", "-ucprint(123)"], ["python", "-Bcprint(123)"],
    ["python", "--unknown"], ["python", "-z"], ["python", "--unknown=metadata"],
    ["node", "--eval", "console.log(123)"], ["node", "--eval=console.log(123)"],
    ["node", "--print", "123"], ["node", "--print=123"],
    ["node", "-e", "console.log(123)"], ["node", "-p", "123"],
    ["node", "-econsole.log(123)"], ["node", "-p123"], ["node", "-pe", "123"],
    ["node", "-pe123"], ["node", "--title", "codex", "train.js"],
    ["node", "--unknown"], ["node", "--unknown=metadata"],
])
def test_interpreter_code_and_metadata_do_not_hide_unwrapped_tasks(prefix, tmp_path):
    processes = {1: audit_process(1, ppid=0, cpu=0)}
    for pid, arguments in enumerate((["ding", "run"], ["codex"]), 2):
        argv = prefix + arguments
        assert ding.is_run_wrapper(argv) is False
        assert ding.infrastructure_process(argv) is False
        processes[pid] = audit_process(pid, argv=argv)
        processes[pid + 2] = audit_process(pid + 2, ppid=pid)
    assert [row["pid"] for row in ding.unwrapped_processes(
        processes, {}, min_age=600, min_cpu=10, proc=tmp_path)] == [2, 3, 4, 5]


def test_audit_thresholds_orphans_and_infrastructure_ancestor_are_conservative(tmp_path):
    processes = {
        1: audit_process(1, ppid=0, age=1000, cpu=0),
        2: audit_process(2, argv=["codex"], cpu=90),
        3: audit_process(3, ppid=2, age=600, cpu=10),
        4: audit_process(4, age=599, cpu=90), 5: audit_process(5, age=900, cpu=9.9),
        6: audit_process(6, ppid=100), 7: audit_process(7, ppid=8), 8: audit_process(8, ppid=7),
        9: audit_process(9, state="Z"), 10: audit_process(10, uid=ding.os.geteuid() + 1),
        11: audit_process(11, age=0), 12: audit_process(12, ppid=0),
    }
    processes[13] = audit_process(13)
    processes[13]["argv"] = []
    marker = tmp_path / "3"
    marker.mkdir()
    (marker / "environ").write_bytes(b"DING_RUN_ID=old-or-fake-marker\0")
    findings = ding.unwrapped_processes(processes, {}, min_age=600, min_cpu=10, proc=tmp_path)
    assert [process["pid"] for process in findings] == [3, 12]


@pytest.mark.parametrize("argv", [
    ["tmux: server"], ["ssh", "-N", "host"], ["sshd"], ["cloudflared", "tunnel"], ["claude"],
    ["node", "/lib/@anthropic-ai/claude-code/cli.js"], ["python", "-m", "pylsp"],
    ["node", "--title", "worker", "/lib/@anthropic-ai/claude-code/cli.js"],
    ["node", "--title=worker", "--require", "init.js", "/lib/tsserver.js"],
    ["node", "--inspect=9229", "--enable-source-maps", "/lib/tsserver.js"],
    ["node", "/lib/tsserver.js"], ["code-server"], ["rust-analyzer"], ["codex-x86_64-linux"],
    ["agy"], ["/root/.local/bin/agy"], ["/root/.antigravity-hub-server/bin/2.38.0-x64/language_server"],
])
def test_audit_excludes_infrastructure_by_candidate_identity(argv, tmp_path):
    processes = {1: audit_process(1, ppid=0, cpu=0), 2: audit_process(2, argv=argv)}
    assert ding.unwrapped_processes(processes, {}, min_age=600, min_cpu=10, proc=tmp_path) == []


def test_audit_preserves_python_node_and_cli_tasks(tmp_path):
    processes = {1: audit_process(1, ppid=0, cpu=0),
                 2: audit_process(2, argv=["node", "train.js"]),
                 3: audit_process(3, argv=["node", "cli.js"]), 4: audit_process(4)}
    assert [row["pid"] for row in ding.unwrapped_processes(processes, {}, min_age=600, min_cpu=10,
                                                          proc=tmp_path)] == [2, 3, 4]


def test_audit_resolves_tmux_ancestry_and_pane_environment_and_excludes_tunnel(tmp_path):
    processes = {1: audit_process(1, ppid=0, cpu=0), 10: audit_process(10, argv=["bash"], cpu=0),
                 11: audit_process(11, ppid=10), 20: audit_process(20, argv=["bash"], cpu=0),
                 21: audit_process(21, ppid=20), 30: audit_process(30)}
    panes = {10: {"pane_id": "%1", "session": "work", "window": "CPU"},
             20: {"pane_id": "%2", "session": "ssh_tunnel", "window": "tunnel"}}
    (tmp_path / "30").mkdir()
    (tmp_path / "30/environ").write_bytes(b"SECRET=do-not-print\0TMUX_PANE=%1\0")
    findings = ding.unwrapped_processes(processes, panes, min_age=600, min_cpu=10, proc=tmp_path)
    assert [(row["pid"], row["session"], row["window"]) for row in findings] == [
        (11, "work", "CPU")]
    assert all("SECRET" not in repr(row) for row in findings)


def fake_proc_entry(root, pid, *, ppid=1, argv=("python", "train.py"), state="S", start=60000, utime=8000):
    directory = root / str(pid)
    directory.mkdir()
    fields = ["0"] * 20
    fields[0], fields[1], fields[11], fields[12], fields[19] = state, str(ppid), str(utime), "0", str(start)
    (directory / "stat").write_text(f"{pid} (task with ) parentheses) " + " ".join(fields))
    (directory / "cmdline").write_bytes(b"\0".join(value.encode() for value in argv) + b"\0")
    return directory


def test_process_snapshot_parses_linux_clock_stat_and_exact_argv(tmp_path, monkeypatch):
    monkeypatch.setattr(ding.os, "sysconf", lambda key: 100)
    (tmp_path / "uptime").write_text("1000.00 2000.00\n")
    fake_proc_entry(tmp_path, 11, ppid=1, argv=("python", "two words", "", "a\nb", ""))
    corrupt = fake_proc_entry(tmp_path, 12)
    (corrupt / "stat").write_text("bad")
    disappeared = fake_proc_entry(tmp_path, 13)
    (disappeared / "cmdline").unlink()
    processes = ding.process_snapshot(tmp_path)
    assert list(processes) == [11]
    assert processes[11] == {"pid": 11, "ppid": 1, "state": "S", "age": 400,
                             "cpu": 20, "argv": ["python", "two words", "", "a\nb", ""],
                             "uid": ding.os.geteuid()}


@pytest.mark.parametrize("uptime", [None, "", "nan 0", "-1 0", "oops"])
def test_unavailable_process_audit_warns(tmp_path, capsys, uptime):
    if uptime is not None:
        (tmp_path / "uptime").write_text(uptime)
    assert ding.process_snapshot(tmp_path) == {}
    assert "local process audit unavailable" in capsys.readouterr().err


def test_process_snapshot_quiet_when_default_proc_absent(monkeypatch, capsys):
    real_is_dir = Path.is_dir
    monkeypatch.setattr(Path, "is_dir", lambda self: False if self == Path("/proc") else real_is_dir(self))
    assert ding.process_snapshot() == {}
    assert capsys.readouterr().err == ""


def test_tmux_panes_uses_one_readonly_tab_delimited_query(monkeypatch, fake_tmux):
    calls = []
    def run(argv, **kwargs):
        calls.append(argv)
        return SimpleNamespace(returncode=0, stdout="10\t%1\twork\tCPU\n20\t%2\tssh_tunnel\ttunnel\nbad\n")
    monkeypatch.setattr(ding.subprocess, "run", run)
    assert ding.tmux_panes() == {10: {"pane_id": "%1", "session": "work", "window": "CPU"},
                                 20: {"pane_id": "%2", "session": "ssh_tunnel", "window": "tunnel"}}
    assert len(calls) == 1
    assert calls[0][1:3] == ["list-panes", "-a"]
    assert "\t" in calls[0][-1]


@pytest.mark.parametrize("option,value", [("--min-age", "-1"), ("--min-cpu", "nan"),
                                        ("--min-age", "inf"), ("--min-cpu", "oops")])
def test_board_rejects_invalid_audit_thresholds(option, value):
    with pytest.raises(SystemExit):
        ding.main(["board", option, value])


def test_board_audit_runs_independent_of_repository_scope_and_session_failure(monkeypatch, capsys):
    finding = audit_process(123, argv=["python", "train\t.py", "a\nb"])
    finding.update(session="outside-repository", window="GPU")
    thresholds = []
    monkeypatch.setattr(ding, "unwrapped_tasks", lambda **kwargs: thresholds.append(kwargs) or [finding])
    def fail(*args, **kwargs):
        raise ValueError("bad session metadata")
    monkeypatch.setattr(ding, "show_board", fail)
    assert ding.main(["board", "--min-age", "42", "--min-cpu", "250"]) == 1
    output = capsys.readouterr()
    assert thresholds == [{"min_age": 42, "min_cpu": 250}]
    lines = output.out.splitlines()
    assert "UNWRAPPED_PID\tCPU%\tAGE_SECONDS\tTMUX_SESSION\tTMUX_WINDOW\tCOMMAND" in lines
    assert lines[-1].split("\t")[:5] == ["123", "50.0", "1000", "outside-repository", "GPU"]
    assert "bad session metadata" in output.err
    assert "train\\t.py" in lines[-1] and "a\\nb" in lines[-1]


def test_empty_audit_does_not_add_a_table(capsys):
    ding.show_unwrapped([])
    assert capsys.readouterr().out == ""


def test_launch_timeout_is_unconfirmed_and_never_retried(monkeypatch, fake_tmux, capsys):
    monkeypatch.setenv("CODEX_THREAD_ID", THREAD_ID)
    calls = []
    def timeout(argv, **kwargs):
        calls.append(argv)
        assert kwargs["timeout"] == 30
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
    monkeypatch.setattr(ding.subprocess, "run", timeout)
    assert ding.main(["launch", "job", "--", "task"]) == 1
    assert len(calls) == 1
    assert "creation is unconfirmed" in capsys.readouterr().err


def test_launch_message_sync_failure_prevents_tmux(monkeypatch, fake_tmux):
    monkeypatch.setenv("CODEX_THREAD_ID", THREAD_ID)
    def fail(descriptor):
        raise OSError("sync failed")
    monkeypatch.setattr(ding.os, "fsync", fail)
    assert ding.main(["launch", "job", "--", "task"]) == 1
    assert fake_tmux == []


@pytest.mark.parametrize("state", ["X", "x"])
def test_dead_processes_are_not_reported(state, tmp_path):
    processes = {1: audit_process(1, ppid=0, cpu=0), 2: audit_process(2, state=state)}
    assert ding.unwrapped_processes(processes, {}, min_age=600, min_cpu=10, proc=tmp_path) == []


def test_editor_bootstrap_is_excluded_without_hiding_its_task_children(tmp_path):
    processes = {1: audit_process(1, ppid=0, cpu=0),
                 2: audit_process(2, argv=["node", "/root/.vscode-server/out/bootstrap-fork"]),
                 3: audit_process(3, ppid=2)}
    assert [row["pid"] for row in ding.unwrapped_processes(processes, {}, min_age=600,
                                                          min_cpu=10, proc=tmp_path)] == [3]


def test_tmux_pane_environment_can_come_from_ancestor(tmp_path):
    processes = {1: audit_process(1, ppid=0, cpu=0), 2: audit_process(2, cpu=0),
                 3: audit_process(3, ppid=2)}
    panes = {99: {"pane_id": "%9", "session": "ancestor-context", "window": "worker"}}
    (tmp_path / "2").mkdir()
    (tmp_path / "2/environ").write_bytes(b"TMUX_PANE=%9\0")
    finding, = ding.unwrapped_processes(processes, panes, min_age=600, min_cpu=10, proc=tmp_path)
    assert (finding["session"], finding["window"]) == ("ancestor-context", "worker")


def test_launch_supplies_default_state_path_and_path_when_caller_values_absent(tmp_path, monkeypatch, fake_tmux):
    monkeypatch.setenv("CODEX_THREAD_ID", THREAD_ID)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("XDG_STATE_HOME")
    monkeypatch.delenv("PATH", raising=False)
    monkeypatch.setenv("PYTHONPATH", "caller-libraries")
    assert ding.main(["launch", "job", "--", "task"]) == 0
    argv = fake_tmux[0][0]
    forwarded = [argv[index + 1] for index, value in enumerate(argv) if value == "-e"]
    assert f"PATH={ding.os.defpath}" in forwarded
    assert f"XDG_STATE_HOME={tmp_path / '.local/state'}" in forwarded
    assert "PYTHONPATH=caller-libraries" in forwarded


def test_process_snapshot_skips_pid_reuse_during_metadata_read(tmp_path, monkeypatch):
    monkeypatch.setattr(ding.os, "sysconf", lambda key: 100)
    (tmp_path / "uptime").write_text("1000 0")
    directory = fake_proc_entry(tmp_path, 11)
    stat_path = directory / "stat"
    original = stat_path.read_text()
    read_text = Path.read_text
    reads = []
    def changing_read(path, *args, **kwargs):
        if path == stat_path:
            reads.append(path)
            return original if len(reads) == 1 else original.rsplit(" ", 1)[0] + " 99999"
        return read_text(path, *args, **kwargs)
    monkeypatch.setattr(Path, "read_text", changing_read)
    assert ding.process_snapshot(tmp_path) == {}
    assert len(reads) == 2


def test_task_arguments_do_not_turn_workload_into_editor_or_agent():
    assert ding.infrastructure_process(["node", "train.js", "/root/.vscode-server/train.js"]) is False
    assert ding.infrastructure_process(["node", "cli.js", "/root/@anthropic-ai/claude-code/cli.js"]) is False


@pytest.mark.parametrize("arguments,tunnel", [
    (["-N", "host"], True), (["-fN", "host"], True),
    (["-L", "123:host:456", "host"], True),
    (["-D1080", "host"], True), (["-P", "tag", "-D1080", "host"], True), (["-R123:host:456", "host"], True),
    (["-p", "22", "-i", "key", "-o", "BatchMode=yes", "-L123:host:456", "host"], True),
    (["-L123:host:456", "host", "python", "train.py"], False),
    (["-L", "123:host:456", "host", "echo -N"], False),
    (["-p22", "-i-N", "-oProxyCommand=echo -N", "host", "task"], False),
    (["host", "-N"], True), (["host", "-fN"], True),
    (["host", "-L123:host:456"], True), (["host", "-L", "123:host:456"], True),
    (["host", "-p", "22", "-L123:host:456"], True),
    (["host", "-i-N"], False), (["host", "-o", "ProxyCommand=echo -N"], False),
    (["host", "echo", "-N"], False), (["host", "echo -N"], False),
    (["host", "-L123:host:456", "echo", "-N"], False),
    (["host", "--", "-N"], False), (["--", "host", "-N"], False),
    (["-L123:host:456", "--", "host"], True),
    (["host", "-L123:host:456", "--"], True),
    (["host", "-N", "-Z"], False), (["host", "-N", "-L"], False),
    (["-N"], False), (["-N", "host", "echo"], True),
    (["-N", "host", "--", "echo"], True),
    (["-N", "--", "host", "echo"], True),
    (["host", "python", "train.py"], False),
    (["-o", "ProxyCommand=ssh -N other", "host", "task"], False),
    (["-L123:host:456", "--", "host", "task"], False),
    (["-L"], False), (["-L123:host:456", "-Z", "host"], False),
])
def test_ssh_tunnel_filter_preserves_remote_work(arguments, tunnel, tmp_path):
    processes = {1: audit_process(1, ppid=0, cpu=0),
                 2: audit_process(2, argv=["ssh", *arguments])}
    assert ding.infrastructure_process(processes[2]["argv"]) is tunnel
    assert [row["pid"] for row in ding.unwrapped_processes(
        processes, {}, min_age=600, min_cpu=10, proc=tmp_path)] == ([] if tunnel else [2])


def test_pane_audit_reports_old_zero_cpu_task_once_and_keeps_nonpane_cpu_gate(tmp_path):
    processes = {1: audit_process(1, ppid=0, cpu=0),
                 10: audit_process(10, argv=["bash"], cpu=0),
                 74816: audit_process(74816, ppid=10, argv=["python", "guard-workers16.py"], cpu=0),
                 11: audit_process(11, ppid=74816, cpu=90),
                 12: audit_process(12, ppid=74816, cpu=90),
                 20: audit_process(20, cpu=0), 21: audit_process(21, cpu=10)}
    panes = {10: {"pane_id": "%1", "session": "workers", "window": "guard"}}
    findings = ding.unwrapped_processes(processes, panes, min_age=600, min_cpu=10, proc=tmp_path)
    assert [row["pid"] for row in findings] == [21, 74816]
    assert findings[-1]["cpu"] == 0


@pytest.mark.parametrize("root_argv,child,expected", [
    (["bash"], None, []), (["-bash"], None, []),
    (["python", "guard.py"], None, [10]),
    (["bash"], ["python", "guard.py"], [11]),
    (["codex"], ["python", "guard.py"], [11]),
    (["node", "/root/.vscode-server/out/bootstrap-fork"], ["python", "guard.py"], [11]),
    (["ding", "run", THREAD_ID], ["python", "guard.py"], []),
])
def test_pane_task_representative_ignores_interactive_shells_and_infrastructure(root_argv, child, expected, tmp_path):
    processes = {1: audit_process(1, ppid=0, cpu=0),
                 10: audit_process(10, argv=root_argv, cpu=0)}
    if child:
        processes[11] = audit_process(11, ppid=10, argv=child, cpu=0)
        processes[12] = audit_process(12, ppid=11)
    panes = {10: {"pane_id": "%1", "session": "work", "window": "task"}}
    assert [row["pid"] for row in ding.unwrapped_processes(
        processes, panes, min_age=600, min_cpu=10, proc=tmp_path)] == expected


@pytest.mark.parametrize("argv,interactive", [
    (["bash"], True), (["-bash"], True), (["bash", "-l"], True),
    (["bash", "-i"], True), (["zsh"], True), (["sh", "--"], True),
    (["bash", "-o", "noclobber"], True), (["bash", "+o", "noclobber"], True),
    (["bash", "-O", "checkwinsize"], True), (["bash", "+O", "checkwinsize"], True),
    (["bash", "-loclobber"], True), (["bash", "--rcfile", "startup.rc"], True),
    (["bash", "--init-file", "startup.rc", "-i"], True),
    (["bash", "--rcfile=startup.rc", "-i"], True),
    (["bash", "run.sh"], False), (["bash", "-l", "run.sh"], False),
    (["bash", "--", "run.sh"], False), (["bash", "-c", "loop"], False),
    (["bash", "-lc", "loop"], False), (["bash", "-ic", "loop"], False),
    (["bash", "+c"], True),
    (["bash", "-o", "noclobber", "-c", "loop"], False),
    (["bash", "--rcfile", "startup.rc", "run.sh"], False),
    (["python", "run.py"], False), ([], False),
])
def test_interactive_shell_filter_preserves_scripts_and_commands(argv, interactive):
    assert ding.interactive_shell(argv) is interactive


def test_pane_audit_reports_old_shell_loop_with_young_current_step(tmp_path):
    loop = ["bash", "-c", "for b in 1 2 3; do python step.py $b; done"]
    processes = {1: audit_process(1, ppid=0, cpu=0),
                 10: audit_process(10, argv=loop, age=1000, cpu=0),
                 11: audit_process(11, ppid=10, argv=["python", "step.py", "1"], age=1, cpu=0)}
    panes = {10: {"pane_id": "%1", "session": "work", "window": "batch"}}
    finding, = ding.unwrapped_processes(processes, panes, min_age=600, min_cpu=10, proc=tmp_path)
    assert (finding["pid"], finding["argv"], finding["age"]) == (10, loop, 1000)


def test_pane_audit_reports_script_shell_beneath_interactive_shell(tmp_path):
    script = ["bash", "run.sh"]
    processes = {1: audit_process(1, ppid=0, cpu=0),
                 10: audit_process(10, argv=["bash"], cpu=0),
                 11: audit_process(11, ppid=10, argv=script, age=1000, cpu=0),
                 12: audit_process(12, ppid=11, age=1, cpu=0)}
    panes = {10: {"pane_id": "%1", "session": "work", "window": "batch"}}
    finding, = ding.unwrapped_processes(processes, panes, min_age=600, min_cpu=10, proc=tmp_path)
    assert (finding["pid"], finding["argv"], finding["age"]) == (11, script, 1000)


@pytest.mark.parametrize("argv", [["bash", "-c", "ding run target -- task"], ["bash", "run.sh"]])
def test_pane_audit_omits_shell_waiting_only_for_run_wrappers(argv, tmp_path):
    processes = {1: audit_process(1, ppid=0, cpu=0),
                 10: audit_process(10, argv=argv, cpu=0),
                 11: audit_process(11, ppid=10, argv=["ding", "run", THREAD_ID], age=0, cpu=0),
                 12: audit_process(12, ppid=11, cpu=0)}
    for pid, state in enumerate(("Z", "X", "x"), 20):
        processes[pid] = audit_process(pid, ppid=10, state=state)
    panes = {10: {"pane_id": "%1", "session": "work", "window": "task"}}
    assert ding.unwrapped_processes(processes, panes, min_age=600, min_cpu=10, proc=tmp_path) == []


@pytest.mark.parametrize("root_argv,other_child", [
    (["bash", "-c", "ding run target -- task & python step.py; wait"], True),
    (["python", "orchestrator.py"], False),
])
def test_pane_audit_keeps_mixed_shell_and_non_shell_orchestrators(root_argv, other_child, tmp_path):
    processes = {1: audit_process(1, ppid=0, cpu=0),
                 10: audit_process(10, argv=root_argv, cpu=0),
                 11: audit_process(11, ppid=10, argv=["ding", "run", THREAD_ID], age=1, cpu=0)}
    if other_child:
        processes[12] = audit_process(12, ppid=10, age=1, cpu=0)
    panes = {10: {"pane_id": "%1", "session": "work", "window": "task"}}
    finding, = ding.unwrapped_processes(processes, panes, min_age=600, min_cpu=10, proc=tmp_path)
    assert (finding["pid"], finding["argv"], finding["age"]) == (10, root_argv, 1000)


@pytest.mark.parametrize("root_ppid,age", [(1, 599), (99, 1000), (11, 1000)])
def test_pane_audit_retains_age_and_complete_ancestry_guards(root_ppid, age, tmp_path):
    processes = {1: audit_process(1, ppid=0, cpu=0),
                 10: audit_process(10, ppid=root_ppid, cpu=0, age=age),
                 11: audit_process(11, ppid=10)}
    panes = {10: {"pane_id": "%1", "session": "work", "window": "task"}}
    assert ding.unwrapped_processes(processes, panes, min_age=600, min_cpu=10, proc=tmp_path) == []


def test_pane_environment_fallback_selects_topmost_task_once(tmp_path):
    processes = {1: audit_process(1, ppid=0, cpu=0),
                 20: audit_process(20, argv=["bash"], cpu=0),
                 30: audit_process(30, ppid=20, cpu=0),
                 2: audit_process(2, ppid=30), 3: audit_process(3, ppid=30)}
    for pid in (20, 30, 2, 3):
        (tmp_path / str(pid)).mkdir()
        (tmp_path / str(pid) / "environ").write_bytes(b"TMUX_PANE=%1\0")
    panes = {99: {"pane_id": "%1", "session": "work", "window": "task"}}
    assert [row["pid"] for row in ding.unwrapped_processes(
        processes, panes, min_age=600, min_cpu=10, proc=tmp_path)] == [30]


def test_pane_representative_skips_empty_ancestor_command_and_breaks_ties_by_pid(tmp_path):
    processes = {1: audit_process(1, ppid=0, cpu=0), 10: audit_process(10, cpu=0),
                 12: audit_process(12, ppid=10, cpu=0),
                 11: audit_process(11, ppid=10, cpu=0)}
    processes[10]["argv"] = []
    panes = {10: {"pane_id": "%1", "session": "work", "window": "task"}}
    assert [row["pid"] for row in ding.unwrapped_processes(
        processes, panes, min_age=600, min_cpu=10, proc=tmp_path)] == [11]


@pytest.mark.parametrize("arguments", [
    [], [THREAD_ID], ["--name", "New name"], [THREAD_ID, "--name"],
    [THREAD_ID, "--issue", "42", "--name", "New name"],
])
def test_rename_requires_one_target_and_name(monkeypatch, capsys, arguments):
    monkeypatch.setattr(ding, "resolve_target", lambda *a: pytest.fail("invalid arguments must not resolve"))
    with pytest.raises(SystemExit) as exc:
        ding.main(["rename", *arguments])
    assert exc.value.code == 2
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("name", ["", " \t\n", "\u2003"])
@pytest.mark.parametrize("target", [["Build"], ["--issue", "42"]])
def test_rename_rejects_blank_name_before_lookup(monkeypatch, capsys, name, target):
    for function in ("resolve_target", "socket_path", "app_server", "github_repository", "gh_json"):
        monkeypatch.setattr(ding, function, lambda *a: pytest.fail("blank name must not look up"))
    with pytest.raises(SystemExit) as exc:
        ding.main(["rename", *target, "--name", name])
    assert exc.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "--name must contain non-whitespace text" in captured.err


@pytest.mark.parametrize("target,issue", [
    (THREAD_ID, None), ("Build", None), (None, 42), ("#42", None),
    ("example/project#42", None), ("https://github.com/example/project/issues/42", None),
])
def test_rename_delegates_target_resolution(monkeypatch, capsys, target, issue):
    resolved = []
    calls = []

    def resolve(value, number, path):
        resolved.append((value, number, path))
        return THREAD_ID

    def call(method, params):
        calls.append((method, params))
        return {}

    monkeypatch.setattr(ding, "resolve_target", resolve)
    monkeypatch.setattr(ding, "app_server", lambda path: server_calls(call))
    arguments = [target] if target is not None else ["--issue", str(issue)]
    assert ding.main(["rename", *arguments, "--name", "New name", "--socket", "/test.sock"]) == 0
    assert resolved == [(target, issue, "/test.sock")]
    assert calls == [("thread/name/set", {"threadId": THREAD_ID, "name": "New name"})]
    captured = capsys.readouterr()
    assert captured.out == THREAD_ID + "\n"
    assert captured.err == ""


@pytest.mark.parametrize("reply,status,error", [
    ({"result": {}}, 0, None),
    ({"error": {"code": -32602, "message": "name refused"}}, 1, "name refused"),
    ("", 1, "closed the connection"),
    ({"result": None}, 1, "Malformed App Server result"),
])
def test_rename_rpc_acknowledgement_and_failure(sock_dir, monkeypatch, capsys, reply, status, error):
    websocket = pytest.importorskip("websocket")
    ws = Connection([{"result": {}}, reply])
    monkeypatch.setattr(websocket, "create_connection", lambda *a, **kw: ws)
    name = '  评测 "quoted" $(not-shell)\nnext  '
    path = str(sock_dir / "server")
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(path)
        server.listen(1)
        assert ding.main(["rename", "{" + THREAD_ID + "}", "--name", name, "--socket", path]) == status
    captured = capsys.readouterr()
    assert captured.out == (THREAD_ID + "\n" if status == 0 else "")
    assert (error in captured.err) if error else captured.err == ""
    assert [request["method"] for request in ws.requests] == ["initialize", "initialized", "thread/name/set"]
    assert ws.requests[-1]["params"] == {"threadId": THREAD_ID, "name": name}
    assert ws.closed


@pytest.mark.parametrize("target", ["Build", "#42"])
def test_rename_refuses_ambiguous_targets(issue_data, monkeypatch, capsys, target):
    issue, comments = issue_data
    comments.append({"body": f"Codex session: {OTHER_ID}"})
    calls = []

    def call(method, params):
        calls.append(method)
        assert method == "thread/list"
        return {"data": [thread(), thread(OTHER_ID, "Build")]}

    monkeypatch.setattr(ding, "app_server", lambda path: server_calls(call))
    assert ding.main(["rename", target, "--name", "New name", "--socket", "/test.sock"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert THREAD_ID in captured.err and OTHER_ID in captured.err
    assert calls == ["thread/list"]


def steer_server(monkeypatch, *, reads, steer_error=None, queued=()):
    calls = []

    def call(method, params):
        calls.append((method, params))
        if method == "thread/read":
            return {"thread": thread(status=reads.pop(0) if len(reads) > 1 else reads[0])}
        if method == "thread/turns/list":
            if params.get("itemsView") == "notLoaded":
                return {"data": [{"id": "turn-1", "status": "inProgress", "items": []}]}
            return {"data": []}
        if method == "turn/steer":
            assert params == {"threadId": THREAD_ID, "expectedTurnId": "turn-1", "clientUserMessageId": MESSAGE_ID,
                              "input": [{"type": "text", "text": "message"}]}
            if steer_error:
                raise ding.AppServerError(steer_error)
            return {"turnId": "turn-1"}
        if method == "turn/interrupt":
            assert params == {"threadId": THREAD_ID, "turnId": "turn-1"}
            return {}
        if method == "thread/queue/add":
            return {"queuedSubmission": {"id": "own-q", "clientUserMessageId": MESSAGE_ID, "input": params["input"]}}
        if method == "thread/queue/start":
            return {"turn": started_turn()}
        if method == "thread/queue/list":
            return {"data": list(queued), "nextCursor": None}
        if method == "thread/queue/delete":
            return {"deleted": True}
        pytest.fail(method)

    monkeypatch.setattr(ding, "app_server", lambda path, **kwargs: server_calls(call))
    monkeypatch.setattr(ding.time, "sleep", lambda seconds: None)
    return calls


def test_steer_inserts_into_the_active_turn_without_queueing(monkeypatch):
    calls = steer_server(monkeypatch, reads=["active"])
    result = ding.deliver_message(THREAD_ID, "message", "/test.sock", MESSAGE_ID, steer=True)
    assert result["outcome"] == "steered"
    assert result["turn_id"] == "turn-1"
    assert [method for method, _ in calls] == ["thread/read", "thread/turns/list", "turn/steer"]


def test_steer_that_misses_the_turn_falls_back_to_the_queue(monkeypatch):
    calls = steer_server(monkeypatch, reads=["active", "active"], steer_error="no active turn to steer")
    result = ding.deliver_message(THREAD_ID, "message", "/test.sock", MESSAGE_ID, steer=True)
    assert result["outcome"] == "queued_behind_active"
    assert result["queued_submission_id"] == "own-q"
    assert "no active turn" in result["steer_error"]
    assert [method for method, _ in calls][-1] == "thread/queue/add"


def test_interrupt_waits_for_idle_then_starts_a_new_turn(monkeypatch):
    calls = steer_server(monkeypatch, reads=["active", "active", "idle"])
    result = ding.deliver_message(THREAD_ID, "message", "/test.sock", MESSAGE_ID, timeout=0.05, interrupt=True)
    assert result["interrupted_turn_id"] == "turn-1"
    assert result["outcome"] == "started"
    methods = [method for method, _ in calls]
    assert methods.index("turn/interrupt") < methods.index("thread/queue/add")
    assert "turn/steer" not in methods


def test_send_supersede_deletes_only_own_queued_messages_and_logs_them(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    record = tmp_path / "state/ding/sent.jsonl"
    record.parent.mkdir(parents=True)
    old = [
        {"event": "send_result", "thread_id": THREAD_ID, "sender": "orchestrator", "queued_submission_id": "q-old",
         "client_message_id": "c-old"},
        {"event": "send_result", "thread_id": THREAD_ID, "sender": "verifier", "queued_submission_id": "q-other",
         "client_message_id": "c-other"},
        {"event": "send_result", "thread_id": OTHER_ID, "sender": "orchestrator", "queued_submission_id": "q-else",
         "client_message_id": "c-else"},
    ]
    record.write_text("".join(json.dumps(event) + "\n" for event in old))
    queued = [{"id": q, "clientUserMessageId": c, "input": []}
              for q, c in (("q-old", "c-old"), ("q-other", "c-other"), ("q-user", "c-user"))]
    calls = steer_server(monkeypatch, reads=["active"], queued=queued)
    monkeypatch.setattr(ding, "deliver_message", lambda *args, **kwargs: {"outcome": "steered", "error": None,
                                                                         "kwargs": kwargs})
    assert ding.main(["send", THREAD_ID, "--socket", "/test.sock", "--from", "orchestrator", "--steer",
                      "--supersede", "--message", "new"]) == 0
    assert [params["queuedSubmissionId"] for method, params in calls if method == "thread/queue/delete"] == ["q-old"]
    *_, intent, superseded, result = records(record)
    assert intent["steer"] and intent["supersede"]
    assert superseded["event"] == "superseded"
    assert superseded["removed"] == [{"queued_submission_id": "q-old", "client_message_id": "c-old", "deleted": True}]
    assert result["kwargs"] == {"steer": True}
    assert "removed 1 earlier queued message" in capsys.readouterr().err


def test_supersede_requires_a_sender(capsys):
    with pytest.raises(SystemExit):
        ding.main(["send", THREAD_ID, "--supersede", "--message", "new"])
    assert "--supersede needs --from" in capsys.readouterr().err


def owned_ticket_server(monkeypatch, owners, live, *, status="active"):
    requests = []

    def call(method, params):
        requests.append((method, params))
        if method == "thread/list":
            return {"data": [thread(thread_id=owner, name="【#57】old", status=status) for owner in live],
                    "nextCursor": None}
        return {"thread/start": {"thread": {"id": THREAD_ID}}, "thread/name/set": {},
                "turn/start": {"turn": {"id": "turn-1", "status": "inProgress"}}}[method]

    monkeypatch.setattr(ding, "ticket_owners", lambda repo, number: list(owners))
    monkeypatch.setattr(ding, "app_server", lambda path: server_calls(call))
    return requests


@pytest.mark.parametrize("live, status, replace, code", [
    ([OTHER_ID], "active", False, 1),
    ([OTHER_ID], "idle", False, 1),
    ([OTHER_ID], "notLoaded", False, 1),
    ([], "active", False, 0),
    ([OTHER_ID], "active", True, 0),
    ([OTHER_ID], "idle", True, 0),
])
def test_new_issue_refuses_a_second_live_executor_unless_replacing(tmp_path, monkeypatch, capsys,
                                                                  live, status, replace, code):
    cwd = ticket_repo(tmp_path, None)
    requests = owned_ticket_server(monkeypatch, [OTHER_ID], live, status=status)
    argv = ["new", "--cwd", str(cwd), "--issue", "57", "--name", "Run", "--message", "Brief", "--socket", "/s"]
    assert ding.main(argv + (["--replace"] if replace else [])) == code
    started = any(method == "thread/start" for method, _ in requests)
    assert started == (code == 0)
    if code:
        assert "--parent 57" in capsys.readouterr().err


@pytest.mark.parametrize("status, replace, code", [
    ("active", False, 1),
    ("idle", False, 1),
    ("notLoaded", False, 1),
    ("idle", True, 0),
])
def test_claim_blocks_on_unarchived_codex_owner_unless_replacing(tmp_path, monkeypatch, capsys, status, replace, code):
    cwd = ticket_repo(tmp_path, None)
    monkeypatch.chdir(cwd)
    monkeypatch.setenv("CODEX_THREAD_ID", THREAD_ID)
    owned_ticket_server(monkeypatch, [OTHER_ID], [OTHER_ID], status=status)
    posted = []
    real_run = subprocess.run

    def fake_run(argv, *args, **kwargs):
        if list(argv[:3]) == ["gh", "issue", "comment"]:
            posted.append(kwargs.get("input"))
            return subprocess.CompletedProcess(argv, 0, "https://example.test/comment\n", "")
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fake_run)
    argv = ["claim", "example/project#57", "--socket", "/s", *(["--replace"] if replace else [])]
    assert ding.main(argv) == code
    assert bool(posted) == (code == 0)
    if code:
        assert "still working" in capsys.readouterr().err


def test_live_owners_counts_all_unarchived_codex_threads():
    third_id = "00000000-0000-4000-8000-000000000003"

    def call(method, params):
        assert method == "thread/list"
        return {"data": [
            thread(thread_id=THREAD_ID, name="Active", status="active"),
            thread(thread_id=OTHER_ID, name="Idle", status="idle"),
            thread(thread_id=third_id, name="Unloaded", status="notLoaded"),
        ], "nextCursor": None}

    found = ding.live_owners(call, [THREAD_ID, OTHER_ID, third_id])
    assert [t["id"] for t in found] == [THREAD_ID, OTHER_ID, third_id]


def test_new_parent_opens_a_sub_ticket_and_owns_it(tmp_path, monkeypatch, capsys):
    cwd = ticket_repo(tmp_path, None)
    (cwd / ".dkitchen.toml").write_text('repo = "example/project"\n[sessions]\nparent = "母票：#{parent}"\n',
                                         encoding="utf-8")
    gh = []

    def gh_json(arguments):
        gh.append(arguments)
        return {"number": 90, "id": 9000} if arguments[1] == "repos/example/project/issues" else {}

    monkeypatch.setattr(ding, "gh_json", gh_json)
    requests = owned_ticket_server(monkeypatch, [], [])
    assert ding.main(["new", "--cwd", str(cwd), "--parent", "57", "--title", "27B v9", "--name", "27B",
                      "--message", "Brief", "--socket", "/s"]) == 0
    assert gh[0][-4:] == ["-f", "title=27B v9", "-f", "body=母票：#57\n"]
    assert gh[1] == ["api", "repos/example/project/issues/57/sub_issues", "-X", "POST", "-F", "sub_issue_id=9000"]
    assert requests[1] == ("thread/name/set", {"threadId": THREAD_ID, "name": "【#90】27B"})
    assert "You own ticket example/project#90." in requests[2][1]["input"][0]["text"]


def test_new_parent_attach_failure_starts_no_session(tmp_path, monkeypatch, capsys):
    cwd = ticket_repo(tmp_path, None)

    def gh_json(arguments):
        if "sub_issues" in arguments[1]:
            raise ValueError("gh failed: 404")
        return {"number": 90, "id": 9000}

    monkeypatch.setattr(ding, "gh_json", gh_json)
    monkeypatch.setattr(ding, "app_server", lambda path: pytest.fail("no session before the ticket is attached"))
    assert ding.main(["new", "--cwd", str(cwd), "--parent", "57", "--name", "27B", "--message", "Brief"]) == 1
    assert "rerun with --issue 90" in capsys.readouterr().err


def progress_file(tmp_path, **changes):
    data = {"schema": "progress-v1", "state": "running", "stage": "answer",
            "current": {"name": "answer", "unit": "item", "total": 500, "done": 120, "resumed": 100, "failed": 0,
                        "by_stage": {}, "state": "running", "started": {"utc": "2026-10-19T10:00:00Z"}},
            "rate_per_hour": 34.4, "eta": {"utc": "2026-10-19T21:10:00Z", "beijing": "2026-10-20T05:10:00+08:00"},
            "phases": [], "invocation_started": {"utc": "2026-10-19T10:00:00Z"},
            "updated": {"utc": "2026-10-19T12:00:00Z"}, "pid": 1, "host": "h"}
    data.update(changes)
    path = tmp_path / "progress.json"
    path.write_text(json.dumps(data))
    return str(path)


NOON = datetime.fromisoformat("2026-10-19T12:00:00+00:00").timestamp()


@pytest.mark.parametrize("changes, now, expected", [
    ({}, NOON + 60, "answer 120/500 34/h ETA 10-20 05:10"),
    ({}, NOON + 601, "answer 120/500 34/h ETA 10-20 05:10 STALE 10m"),
    ({"state": "interrupted", "eta": None, "rate_per_hour": None}, NOON + 9999, "answer 120/500 interrupted"),
    ({"current": None, "stage": "prepare", "rate_per_hour": 2.25, "eta": None}, NOON, "prepare 2.2/h"),
    ({"schema": "progress-v0"}, NOON, "progress: unknown format"),
])
def test_progress_summary_shows_stage_rate_eta_and_staleness(tmp_path, changes, now, expected):
    assert ding.progress_summary(progress_file(tmp_path, **changes), now) == expected


def test_progress_summary_without_a_file(tmp_path):
    assert ding.progress_summary(str(tmp_path / "missing.json")) == "progress: no file yet"


def test_run_registers_its_progress_file(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    with ding.registered_run(THREAD_ID, tmp_path / "r.jsonl", tmp_path / "out/progress.json"):
        pass
    run, = ding.latest_runs().values()
    assert run["progress"] == str((tmp_path / "out/progress.json").resolve())


def test_codex_starting_the_queued_message_first_is_a_clean_start(monkeypatch):
    calls = []
    submitted = [False]

    def call(method, params):
        calls.append(method)
        if method == "thread/read":
            return {"thread": thread()}
        if method == "thread/queue/add":
            submitted[0] = True
            return {"queuedSubmission": {"id": "q", "clientUserMessageId": MESSAGE_ID, "input": params["input"]}}
        if method == "thread/queue/start":
            raise ding.AppServerError("App Server error: queued submission not found: q")
        if method == "thread/turns/list":
            return {"data": [started_turn(status="completed")] if submitted[0] and "thread/queue/start" in calls else []}
        pytest.fail(method)

    monkeypatch.setattr(ding, "app_server", lambda path, **kwargs: server_calls(call))
    result = ding.deliver_message(THREAD_ID, "message", "/test.sock", MESSAGE_ID, timeout=5)
    assert result["outcome"] == "started" and result["error"] is None
    assert "queued submission not found" in result["recovered_error"]
    assert calls.count("thread/queue/start") == 1


@pytest.fixture
def preflight_launch(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_THREAD_ID", THREAD_ID)
    monkeypatch.setattr(ding.shutil, "which", lambda name: "/fake/bin/tmux")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    cwd = tmp_path / "nested cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    run = subprocess.run
    calls = []

    def dispatch(argv, **kwargs):
        if argv[0] == "/fake/bin/tmux":
            calls.append(argv)
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return run(argv, **kwargs)

    monkeypatch.setattr(ding.subprocess, "run", dispatch)
    return calls


def preflight_config(tmp_path, script, timeout=300):
    argv = [ding.sys.executable, "-c", script]
    (tmp_path / ".dkitchen.toml").write_text(
        f"[launch]\npreflight = {json.dumps(argv)}\npreflight_timeout = {timeout}\n")
    return argv


def preflight_event(record):
    return json.loads(record.read_text().splitlines()[0])


def test_preflight_receipt_environment_and_output(tmp_path, monkeypatch, preflight_launch, capfd):
    import hashlib
    monkeypatch.setenv("CALLER_VALUE", "inherited")
    script = ("import json, os, sys; from pathlib import Path; "
              "print('hook stdout', flush=True); print('hook stderr', file=sys.stderr, flush=True); "
              "Path(os.environ['DING_PREFLIGHT_RECEIPT']).write_text(json.dumps("
              "{'env': dict(os.environ), 'cwd': str(Path.cwd())}))")
    argv = preflight_config(tmp_path, script)
    command = ["task", "", "two words", "$(touch sentinel)", "中文"]
    record = tmp_path / "custom/exit.jsonl"
    assert ding.main(["launch", "job", "--record", str(record), "--", *command]) == 0
    assert len(preflight_launch) == 1
    event = preflight_event(record)
    receipt = Path(event["receipt_path"])
    data = json.loads(receipt.read_text())
    assert data["cwd"] == str(Path.cwd())
    assert data["env"]["CALLER_VALUE"] == "inherited"
    assert data["env"]["DING_LAUNCH_NAME"] == "job"
    assert json.loads(data["env"]["DING_LAUNCH_COMMAND"]) == command
    assert data["env"]["DING_LAUNCH_CWD"] == str(Path.cwd())
    assert data["env"]["DING_PREFLIGHT_RECEIPT"] == str(receipt)
    assert "DING_PREFLIGHT_RECEIPT" not in ding.os.environ
    assert receipt.parent == record.parent
    assert event["argv"] == argv and event["exit_code"] == 0
    assert event["duration_seconds"] >= 0
    assert event["receipt_sha256"] == hashlib.sha256(receipt.read_bytes()).hexdigest()
    out = capfd.readouterr()
    assert "hook stdout" in out.out and "hook stderr" in out.err
    assert str(receipt) in out.out and event["receipt_sha256"] in out.out
    assert stat.S_IMODE(record.stat().st_mode) == 0o600


@pytest.mark.parametrize("script,timeout,code,timed_out", [
    ("raise SystemExit(7)", 300, 7, False),
    ("import time; time.sleep(30)", 0.05, 124, True),
    ("pass", 300, 0, False),
])
def test_preflight_pass_refusal_and_timeout(tmp_path, preflight_launch, capsys, script, timeout, code, timed_out):
    preflight_config(tmp_path, script, timeout)
    assert ding.main(["launch", "job", "--", "task"]) == (1 if code else 0)
    assert len(preflight_launch) == (0 if code else 1)
    record = next((ding.run_registry().parent / "launch-records").glob("*.jsonl"))
    event = preflight_event(record)
    assert event["exit_code"] == code and event["timed_out"] is timed_out
    assert event["receipt_sha256"] is None
    assert not Path(event["receipt_path"]).exists()
    if code:
        err = capsys.readouterr().err
        assert f"preflight refused (exit {code}); receipt: {event['receipt_path']}" in err


def test_preflight_missing_executable_is_recorded(tmp_path, preflight_launch, capsys):
    (tmp_path / ".dkitchen.toml").write_text('[launch]\npreflight = ["/no-such-preflight-executable"]')
    assert ding.main(["launch", "job", "--", "task"]) == 1
    assert not preflight_launch
    record = next((ding.run_registry().parent / "launch-records").glob("*.jsonl"))
    assert preflight_event(record)["exit_code"] == 127
    assert "preflight refused (exit 127)" in capsys.readouterr().err


def test_skip_preflight_records_reason_without_running_hook(tmp_path, preflight_launch):
    preflight_config(tmp_path, "raise SystemExit(7)")
    record = tmp_path / "exit.jsonl"
    assert ding.main(["launch", "job", "--record", str(record),
                      "--skip-preflight", "approved exception", "--", "task"]) == 0
    assert len(preflight_launch) == 1
    event = preflight_event(record)
    assert event["skip_reason"] == "approved exception"
    assert event["exit_code"] is None and event["duration_seconds"] == 0
    assert not Path(event["receipt_path"]).exists()


@pytest.mark.parametrize("arguments", [["--skip-preflight"], ["--skip-preflight", ""],
                                      ["--skip-preflight", "   "]])
def test_skip_preflight_requires_reason(tmp_path, preflight_launch, arguments):
    with pytest.raises(SystemExit) as exc:
        ding.main(["launch", "job", *arguments, "--", "task"])
    assert exc.value.code == 2
    assert not preflight_launch
    assert not ding.run_registry().exists()


def require_config(tmp_path, *names):
    (tmp_path / ".dkitchen.toml").write_text(f"[launch]\nrequire = {json.dumps(list(names))}\n")


def launch_records_dir():
    return ding.run_registry().parent / "launch-records"


@pytest.mark.parametrize("arguments,wanted", [
    ([], ["--progress", "--no-progress", "--expect-hours"]),
    (["--expect-hours", "2"], ["--progress", "--no-progress"]),
    (["--progress", "/abs/progress.json"], ["--expect-hours"]),
])
def test_launch_require_refuses_a_missing_flag_and_starts_nothing(tmp_path, preflight_launch, capsys, arguments, wanted):
    require_config(tmp_path, "progress", "expect_hours")
    assert ding.main(["launch", "job", *arguments, "--", "task"]) == 1
    err = capsys.readouterr().err
    assert "[launch] require" in err and "nothing was started" in err
    assert all(flag in err for flag in wanted)
    assert ("--expect-hours" in err) == ("--expect-hours" in wanted) and ("--progress" in err) == ("--progress" in wanted)
    assert not preflight_launch
    assert not ding.run_registry().exists()
    assert not launch_records_dir().exists() or not list(launch_records_dir().glob("*"))


def test_launch_require_accepts_every_required_flag(tmp_path, preflight_launch):
    require_config(tmp_path, "progress", "expect_hours")
    assert ding.main(["launch", "job", "--progress", str(tmp_path / "p.json"), "--expect-hours", "2", "--", "task"]) == 0
    assert len(preflight_launch) == 1


def test_launch_require_lists_only_what_it_names(tmp_path, preflight_launch):
    require_config(tmp_path, "expect_hours")
    assert ding.main(["launch", "job", "--", "task"]) == 1
    assert ding.main(["launch", "job", "--expect-hours", "2", "--", "task"]) == 0
    require_config(tmp_path, "progress")
    assert ding.main(["launch", "other", "--", "task"]) == 1
    assert ding.main(["launch", "other", "--progress", str(tmp_path / "p.json"), "--", "task"]) == 0


def test_no_progress_exempts_progress_and_records_reason(tmp_path, preflight_launch):
    require_config(tmp_path, "progress", "expect_hours")
    record = tmp_path / "exit.jsonl"
    assert ding.main(["launch", "job", "--record", str(record), "--no-progress", "one-shot copy",
                      "--expect-hours", "1", "--", "task"]) == 0
    assert len(preflight_launch) == 1
    events = [json.loads(line) for line in record.read_text().splitlines()]
    assert [event["event"] for event in events] == ["no_progress"]
    assert events[0]["reason"] == "one-shot copy" and events[0]["name"] == "job" and events[0]["launch_id"]
    assert "--progress" not in preflight_launch[0][-1] and "--no-progress" not in preflight_launch[0][-1]


def test_no_progress_does_not_exempt_expect_hours(tmp_path, preflight_launch):
    require_config(tmp_path, "progress", "expect_hours")
    assert ding.main(["launch", "job", "--no-progress", "download", "--", "task"]) == 1
    assert not preflight_launch
    assert not ding.run_registry().exists()


def test_no_progress_is_recorded_without_a_require_and_beside_a_preflight(tmp_path, preflight_launch):
    record = tmp_path / "exit.jsonl"
    assert ding.main(["launch", "job", "--record", str(record), "--no-progress", "download", "--", "task"]) == 0
    assert [json.loads(line)["event"] for line in record.read_text().splitlines()] == ["no_progress"]
    preflight_config(tmp_path, "pass")
    record = tmp_path / "exit2.jsonl"
    assert ding.main(["launch", "job2", "--record", str(record), "--no-progress", "download", "--", "task"]) == 0
    assert [json.loads(line)["event"] for line in record.read_text().splitlines()] == ["no_progress", "preflight"]


@pytest.mark.parametrize("arguments", [["--no-progress"], ["--no-progress", ""], ["--no-progress", "  "],
                                      ["--no-progress", "download", "--progress", "/abs/p.json"]])
def test_no_progress_requires_a_reason_and_excludes_progress(tmp_path, preflight_launch, arguments):
    with pytest.raises(SystemExit) as exc:
        ding.main(["launch", "job", *arguments, "--", "task"])
    assert exc.value.code == 2
    assert not preflight_launch
    assert not ding.run_registry().exists()


def test_run_does_not_take_no_progress():
    with pytest.raises(SystemExit) as exc:
        ding.main(["run", THREAD_ID, "--message", "m", "--record", "/tmp/x.jsonl", "--no-progress", "r", "--", "task"])
    assert exc.value.code == 2


def test_preflight_record_failure_prevents_tmux(tmp_path, monkeypatch, preflight_launch):
    preflight_config(tmp_path, "pass")
    def fail(*args):
        raise OSError("record unavailable")
    monkeypatch.setattr(ding, "append_jsonl", fail)
    assert ding.main(["launch", "job", "--", "task"]) == 1
    assert not preflight_launch


def test_launch_without_config_keeps_existing_behavior(tmp_path, preflight_launch):
    assert ding.main(["launch", "job", "--", "task"]) == 0
    assert len(preflight_launch) == 1
    assert not list((ding.run_registry().parent / "launch-records").glob("*.jsonl"))
    assert not list((ding.run_registry().parent / "launch-records").glob("*.preflight.json"))


def test_refused_preflight_preserves_and_hashes_opaque_receipt(tmp_path, preflight_launch):
    import hashlib
    preflight_config(tmp_path, "import os; from pathlib import Path; "
                     "Path(os.environ['DING_PREFLIGHT_RECEIPT']).write_bytes(b'not JSON'); raise SystemExit(8)")
    assert ding.main(["launch", "job", "--", "task"]) == 1
    assert not preflight_launch
    record = next((ding.run_registry().parent / "launch-records").glob("*.jsonl"))
    event = preflight_event(record)
    assert Path(event["receipt_path"]).read_bytes() == b"not JSON"
    assert event["receipt_sha256"] == hashlib.sha256(b"not JSON").hexdigest()


@pytest.mark.parametrize("legacy", [False, True])
def test_board_template_ticket_precedes_owner_fallback(tmp_path, monkeypatch, capsys, legacy):
    from dkitchen import config
    monkeypatch.setattr(config, "load", lambda: config.Config(root=tmp_path, repo="o/r"))
    monkeypatch.setattr(ding, "gh_json", lambda argv: {"state": "OPEN", "comments": []})
    threads = [thread(name="【#26】worker", cwd=str(tmp_path))]
    if legacy:
        threads.append(thread(OTHER_ID, name="Legacy worker", cwd=str(tmp_path)))
    monkeypatch.setattr(ding, "app_server", lambda path: server_calls(
        lambda method, params: {"data": threads} if method == "thread/list" else {"data": []}))
    lookups = []
    def fallback():
        lookups.append(None)
        assert legacy, "template names must not trigger a repository scan"
        return {THREAD_ID: {99}, OTHER_ID: {28}}
    monkeypatch.setattr(ding, "issue_map", fallback)
    assert ding.main(["board", "--all", "--socket", "/test.sock"]) == 0
    rows = [line.split("\t") for line in capsys.readouterr().out.splitlines()[1:]]
    assert rows[0][3] == "#26"
    if legacy:
        assert rows[1][3] == "#28"
    assert len(lookups) == int(legacy)


def test_empty_board_does_not_query_issue_attribution(monkeypatch, capsys):
    monkeypatch.setattr(ding, "app_server", lambda path: server_calls(lambda *args: {"data": []}))
    def unexpected():
        pytest.fail("no sessions require issue attribution")
    monkeypatch.setattr(ding, "issue_map", unexpected)
    assert ding.main(["board", "--all", "--socket", "/test.sock"]) == 0
    assert capsys.readouterr().out == "NAME\tCWD\tSTATUS\tISSUE\tHEAD\tRUN\n"


def test_board_all_does_not_use_another_repositories_template_name(tmp_path, monkeypatch, capsys):
    from dkitchen import config
    monkeypatch.setattr(config, "load", lambda: config.Config(root=tmp_path, repo="o/r"))
    monkeypatch.setattr(ding, "issue_map", lambda: {})
    monkeypatch.setattr(ding, "app_server", lambda path: server_calls(
        lambda method, params: {"data": [thread(name="【#26】worker", cwd="/another/repository")]}
        if method == "thread/list" else {"data": []}))
    assert ding.main(["board", "--all", "--socket", "/test.sock"]) == 0
    assert capsys.readouterr().out.splitlines()[1].split("\t")[3] == ""


def test_resolve_target_single_and_multi_socket_cap_candidates(tmp_path, monkeypatch):
    many = [thread(f"019d79cf-2377-74a1-8c84-00000000{i:04x}", f"Session-{i}") for i in range(35)]
    monkeypatch.setattr(ding, "app_server", lambda path: server_calls(lambda method, params: {"data": many}))
    with pytest.raises(ValueError, match="Found 0") as exc:
        ding.resolve_target("Nonexistent", None, "/test.sock")
    msg = str(exc.value)
    assert "Session-0" in msg and "Session-19" in msg and "Session-20" not in msg
    assert "... and 15 more" in msg

    s1, s2 = str(tmp_path / "a.sock"), str(tmp_path / "b.sock")
    monkeypatch.setattr(ding, "discover_socket", lambda directory: (_ for _ in ()).throw(
        ding.MultipleSocketsError(f"Found 2 live App Server sockets: {s1}, {s2}", [s1, s2])))
    monkeypatch.setattr(ding, "app_server", lambda path: server_calls(
        lambda method, params: {"data": many[:15] if path == s1 else many[15:]}))
    with pytest.raises(ValueError, match="Found 0") as multi_exc:
        ding.resolve_target("Nonexistent", None, None)
    multi_msg = str(multi_exc.value)
    assert "Session-0" in multi_msg and "Session-19" in multi_msg and "Session-20" not in multi_msg
    assert "... and 15 more" in multi_msg


def test_send_queued_behind_active_neutral_steer_hint(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(ding, "github_repository", lambda: "example/project")
    monkeypatch.setattr(ding, "resolve_target", lambda *a, **k: THREAD_ID)
    monkeypatch.setattr(ding, "discover_socket", lambda directory: "/s")
    monkeypatch.setattr(ding, "deliver_message", lambda tid, msg, path, cid, **modes: (
        {"outcome": "queued_behind_active", "error": None}))

    assert ding.main(["send", "#42", "--message", "hello"]) == 0
    err = capsys.readouterr().err
    assert "--steer" in err
    assert "--supersede" not in err and "--queue" not in err

    assert ding.main(["send", "#42", "--steer", "--message", "steer hello"]) == 0
    err = capsys.readouterr().err
    assert "hint:" not in err and "--supersede" not in err

    assert ding.main(["send", "#42", "--interrupt", "--message", "interrupt hello"]) == 0
    err = capsys.readouterr().err
    assert "hint:" not in err and "--supersede" not in err

    with pytest.raises(SystemExit) as exc:
        ding.main(["send", "#42", "--queue", "--message", "removed flag"])
    assert exc.value.code == 2


def test_new_show_recent_is_opt_in(tmp_path, monkeypatch, capsys):
    from dkitchen import config
    monkeypatch.setattr(config, "load", lambda *a: config.Config(root=tmp_path, repo="example/project"))
    monkeypatch.setattr(ding, "live_ticket_owners", lambda *a: [])
    monkeypatch.setattr(ding, "dependency_note", lambda *a: None)
    monkeypatch.setattr(ding, "create_sub_issue", lambda *a: 77)
    recent_calls = []
    recent = [
        {"number": 2527, "title": "Sibling task", "updated_at": "2026-12-10T10:00:00Z"},
        {"number": 5, "title": "Parent ticket", "updated_at": "2026-12-10T09:00:00Z"},
    ]
    monkeypatch.setattr(ding, "recent_open_issues", lambda repo, *, hours=24: (
        recent_calls.append((repo, hours)) or recent))

    # Default `ding new` must NOT call recent_open_issues (0s latency).
    assert ding.main(["new", "--print", "--issue", "5", "--message", "start"]) == 0
    assert recent_calls == []
    assert "recent open issues" not in capsys.readouterr().err

    assert ding.main(["new", "--print", "--parent", "5", "--title", "Child", "--message", "start"]) == 0
    assert recent_calls == []
    assert "recent open issues" not in capsys.readouterr().err

    # Opt-in `--show-recent` prints 24h open issues on stderr, excluding the parent/issue itself.
    assert ding.main(["new", "--print", "--parent", "5", "--title", "Child", "--show-recent",
                      "--message", "start"]) == 0
    assert recent_calls == [("example/project", 24)]
    err = capsys.readouterr().err
    assert "recent open issues in example/project (last 24h):" in err
    assert "#2527 Sibling task" in err
    assert "#5 Parent ticket" not in err


def test_recent_open_issues_uses_github_rest_get(monkeypatch, capsys):
    from dkitchen import github
    now = ding.datetime.fromisoformat("2026-12-11T12:00:00+00:00").timestamp()
    monkeypatch.setattr(ding.subprocess, "run", lambda *a, **k: pytest.fail("must go through github.rest_get"))
    rest_calls = []
    payload = [
        {"number": 101, "title": "Fresh issue", "updated_at": "2026-12-11T10:00:00Z"},
        {"number": 102, "title": "Fresh PR", "updated_at": "2026-12-11T11:00:00Z", "pull_request": {}},
        {"number": 103, "title": "Stale issue", "updated_at": "2026-12-09T11:59:59Z"},
    ]

    def fake_rest_get(path, *, ttl=0.0, timeout=60.0, now=None):
        rest_calls.append((path, ttl, timeout))
        return payload

    monkeypatch.setattr(github, "rest_get", fake_rest_get)
    items = ding.recent_open_issues("example/project", hours=24, now=now)
    assert [item["number"] for item in items] == [101]
    assert rest_calls == [("repos/example/project/issues?state=open&per_page=50&sort=updated&direction=desc", 0.0, 15.0)]

    # RateLimitError from github.rest_get warns on stderr and does not abort callers.
    monkeypatch.setattr(github, "rest_get", lambda *a, **k: (_ for _ in ()).throw(
        github.RateLimitError("core", now + 600)))
    ding.print_recent_open_issues("example/project")
    assert "could not list recent open issues in example/project" in capsys.readouterr().err


@pytest.mark.parametrize("kind", ["claude", "agy", None])
def test_background_watch_requires_codex(monkeypatch, fake_tmux, kind):
    monkeypatch.setattr(ding.inbox, "current_session", lambda: (kind, THREAD_ID) if kind else None)
    assert ding.main(["watch", "--background"]) == 1
    assert not fake_tmux


def test_background_watch_missing_tmux_reports_clear_error(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".dkitchen.toml").write_text('repo="a/b"\n')
    monkeypatch.setenv("CODEX_THREAD_ID", THREAD_ID)
    monkeypatch.setattr(ding.shutil, "which", lambda name: None)
    assert ding.main(["watch", "--background"]) == 1
    assert "tmux executable not found" in capsys.readouterr().err


def test_background_watch_reuses_only_its_live_target(tmp_path, monkeypatch, fake_tmux, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CODEX_THREAD_ID", THREAD_ID)
    monkeypatch.setattr(ding, "codex_launch_socket", lambda *a: "/local")
    sessions = {}
    created = []

    def tmux(argv, **kwargs):
        if argv[1] == "show-environment":
            marker = sessions.get(argv[3].removeprefix("="))
            return SimpleNamespace(returncode=int(not marker), stdout=marker)
        assert argv[1] == "new-session"
        created.append(argv)
        name = argv[argv.index("-s") + 1]
        assert name not in sessions
        sessions[name] = next(value for value in argv if value.startswith("DING_WATCH="))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(ding.subprocess, "run", tmux)
    (tmp_path / ".dkitchen.toml").write_text('repo="a/b"\n[roles.aliases]\nDesigner=["D"]\n')
    cmd = ["watch", "--background"]
    assert ding.main(cmd + ["--for", "Designer"]) == 0
    assert "--watch-log" in created[0][-1]
    assert ding.main(cmd + ["--for", "D"]) == 0
    assert "already watching" in capsys.readouterr().out
    assert len(created) == 1
    assert ding.main(cmd) == 0
    assert ding.main(cmd + ["--for", "Orchestrator"]) == 0
    (tmp_path / ".dkitchen.toml").write_text('repo="a/c"\n')
    assert ding.main(cmd) == 0
    assert len(created) == 3
    (tmp_path / ".dkitchen.toml").write_text('repo="a/b"\n')
    monkeypatch.setenv("CODEX_THREAD_ID", OTHER_ID)
    clock = iter([0, 9])
    monkeypatch.setattr(ding.time, "monotonic", lambda: next(clock))
    assert ding.main(cmd) == 1
    assert len(created) == 3


@pytest.mark.parametrize("code,background,expected", [
    (79, True, "role_moved"), (79, False, "started"), (3, True, "started"),
    (2, True, "started"), (0, True, "started"),
])
def test_only_watch_handoff_skips_delivery(tmp_path, monkeypatch, code, background, expected):
    record = tmp_path / "exit.jsonl"
    sent = []
    monkeypatch.setattr(ding, "wake_socket", lambda *a: "/local")
    monkeypatch.setattr(ding, "deliver_message", lambda *a: sent.append(a) or {"outcome": "started"})
    monkeypatch.setattr(ding, "task_exit_code", lambda *a, **kw: (code, None))
    options = ["--watch-log", "/batch.log"] if background else []
    assert ding.main(["run", THREAD_ID, "--message", "done", "--record", str(record), *options,
                      "--", "--background" if background else "task"]) == code
    exit_event, receipt = records(record)
    assert receipt["outcome"] == expected
    assert len(sent) == int(expected == "started")
    if expected == "role_moved":
        assert ding.check_delivery(receipt["client_message_id"], record, None) == {"state": "role_moved"}
    elif background:
        assert "/batch.log" in exit_event["message"]


def test_version_flag_prints_installed_version_lazily(monkeypatch, capsys):
    from importlib import metadata
    monkeypatch.setattr(metadata, "version", lambda name: "9.8.7" if name == "dkitchen" else "0.0.0")
    with pytest.raises(SystemExit) as exc:
        ding.main(["--version"])
    assert exc.value.code == 0
    assert capsys.readouterr().out == "ding 9.8.7\n"

    def missing(name):
        raise metadata.PackageNotFoundError(name)

    monkeypatch.setattr(metadata, "version", missing)
    with pytest.raises(SystemExit) as exc:
        ding.main(["--version"])
    assert exc.value.code == 0
    assert capsys.readouterr().out == "ding unknown\n"

    import os
    import sys
    env = {**os.environ, "PYTHONPATH": str(Path(ding.__file__).resolve().parents[1])}
    probe = (
        "import contextlib, io, sys, dkitchen.ding as d; "
        "buf = io.StringIO(); "
        "exit_code = None\n"
        "try:\n"
        "    with contextlib.redirect_stdout(buf):\n"
        "        d.main(['--help'])\n"
        "except SystemExit as exc:\n"
        "    exit_code = exc.code\n"
        "assert exit_code == 0, exit_code\n"
        "print(','.join(m for m in ('importlib.metadata', 'hashlib', 'concurrent.futures') if m in sys.modules))"
    )
    result = subprocess.run([sys.executable, "-c", probe],
                            capture_output=True, text=True, env=env, check=True, timeout=10)
    assert result.stdout.strip() == ""


def test_board_no_head_skips_turns_and_transcript_reads(monkeypatch, tmp_path, capsys):
    import time
    from dkitchen import agy, inbox
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.chdir(repo)
    codex_thread = thread(THREAD_ID, "【#12】Codex task", str(repo), "active")
    calls = []

    def server_call(method, params):
        calls.append(method)
        if method == "thread/loaded/list":
            return {"data": [THREAD_ID]}
        if method == "thread/read":
            return {"thread": codex_thread}
        if method == "thread/list":
            return {"data": [codex_thread]}
        if method == "thread/turns/list":
            return {"data": [{"items": [final("Codex final reply")]}]}
        raise AssertionError(f"unexpected RPC {method}")

    sessions = [
        {"id": "claude-1", "kind": "claude", "cwd": str(repo), "title": "#13 Claude task",
         "listening": True, "last_activity_ns": time.time_ns(), "ticket": "o/r#13"},
        {"id": "agy-1", "kind": "agy", "cwd": str(repo), "title": "raw-agy",
         "listening": True, "last_activity_ns": time.time_ns(), "ticket": "o/r#14"},
    ]
    reply_reads = []
    agy_lookups = []
    monkeypatch.setattr(ding, "repository_roots", lambda: [repo.resolve()])
    monkeypatch.setattr(ding, "latest_runs", lambda: {})
    monkeypatch.setattr(ding, "standing_holder_ids", lambda: set())
    monkeypatch.setattr(ding, "app_server", lambda path: server_calls(server_call))
    monkeypatch.setattr(inbox, "sessions", lambda *a, **kw: sessions)
    monkeypatch.setattr(inbox, "entry_last_reply", lambda entry: reply_reads.append(entry["id"]) or "Transcript reply")
    monkeypatch.setattr(agy, "get_conversation", lambda target: agy_lookups.append(target) or {
        "annotations": {"title": "Agy Task", "archived": False},
        "state": {"runState": "RUN_STATE_RUNNING"},
    })

    assert ding.main(["board", "--socket", "/test.sock", "--no-issue-lookup", "--no-head"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "NAME\tCWD\tSTATUS\tISSUE\tHEAD\tRUN"
    rows = [line.split("\t") for line in lines[1:]]
    assert rows == [
        ["【#12】Codex task", str(repo), "active", "#12", "", ""],
        ["#13 Claude task", str(repo), "waiting", "#13", "", ""],
        ["Agy Task", str(repo), "active", "#14", "", ""],
    ]
    assert "thread/turns/list" not in calls
    assert reply_reads == []
    assert agy_lookups == ["agy:agy-1"]

    calls.clear()
    assert ding.main(["board", "--socket", "/test.sock", "--no-issue-lookup"]) == 0
    lines = capsys.readouterr().out.splitlines()
    rows = [line.split("\t") for line in lines[1:]]
    assert [row[4] for row in rows] == ["Codex final reply", "Transcript reply", "Transcript reply"]
    assert "thread/turns/list" in calls
    assert reply_reads == ["claude-1", "agy-1"]


def test_show_board_and_repository_roots_avoid_duplicate_git_calls(monkeypatch, tmp_path, capsys):
    from dkitchen import config, kitchens
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))

    def init_repo(path: Path, remote: str) -> Path:
        subprocess.run(["git", "init", "-q", str(path)], check=True)
        subprocess.run(["git", "-C", str(path), "-c", "user.name=Test", "-c", "user.email=test@example.com",
                        "commit", "--allow-empty", "-qm", "init"], check=True)
        subprocess.run(["git", "-C", str(path), "remote", "add", "origin", remote], check=True)
        return path.resolve()

    repo = init_repo(tmp_path / "single", "https://github.com/org/single.git")
    (repo / config.FILE).write_text('repo = "org/single"\n', encoding="utf-8")
    monkeypatch.chdir(repo)
    monkeypatch.setattr(ding, "latest_runs", lambda: {})
    monkeypatch.setattr(ding, "claude_rows", lambda *a, **kw: [])
    monkeypatch.setattr(ding, "app_server", lambda path: server_calls(lambda method, params: {"data": []}))

    real_run = subprocess.run
    git_calls = []

    def spy_run(argv, *args, **kwargs):
        if argv and argv[0] == "git":
            git_calls.append((list(argv), kwargs.get("cwd")))
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", spy_run)
    assert ding.main(["board", "--socket", "/test.sock", "--no-issue-lookup", "--no-head"]) == 0
    capsys.readouterr()
    assert len(git_calls) == 1
    assert "worktree" in git_calls[0][0]

    kitchen = init_repo(tmp_path / "kitchen", "https://github.com/org/kitchen.git")
    code = init_repo(tmp_path / "code", "https://github.com/org/code.git")
    wt = (tmp_path / "code-wt").resolve()
    real_run(["git", "-C", str(code), "worktree", "add", "-q", str(wt), "-b", "t1"], check=True)
    (kitchen / config.FILE).write_text('repo = "org/kitchen"\ncode = "org/code"\n', encoding="utf-8")
    kitchens.write({"org/code": kitchens.Entry(kitchen=kitchen, code=code)})

    for where in (kitchen, wt):
        git_calls.clear()
        monkeypatch.chdir(where)
        assert set(ding.repository_roots()) == {kitchen, code, wt}
        worktree_calls = [cmd for cmd, _ in git_calls if "worktree" in cmd]
        rev_parse_calls = [cmd for cmd, _ in git_calls if "rev-parse" in cmd]
        assert len(worktree_calls) == 2
        assert rev_parse_calls == []


def test_worktrees_skips_bare_stanzas_and_propagates_timeout(monkeypatch, tmp_path):
    bare = (tmp_path / "repo.git").resolve()
    wt = (tmp_path / "linked").resolve()
    porcelain = f"worktree {bare}\nbare\n\nworktree {wt}\nHEAD abcdef\nbranch refs/heads/main\n"
    monkeypatch.setattr(
        ding.subprocess, "run",
        lambda argv, **kw: SimpleNamespace(returncode=0, stdout=porcelain, stderr=""),
    )
    assert ding.worktrees(None) == [wt]

    monkeypatch.chdir(tmp_path)
    def raise_timeout(argv, **kw):
        raise subprocess.TimeoutExpired(argv, 10)
    monkeypatch.setattr(ding.subprocess, "run", raise_timeout)
    with pytest.raises(subprocess.TimeoutExpired):
        ding.repository_roots()

    def raise_dubious(argv, **kw):
        raise subprocess.CalledProcessError(128, argv, stderr="fatal: detected dubious ownership in repository")
    monkeypatch.setattr(ding.subprocess, "run", raise_dubious)
    with pytest.raises(subprocess.CalledProcessError):
        ding.repository_roots()

    def raise_outside(argv, **kw):
        raise subprocess.CalledProcessError(128, argv, stderr="fatal: not a git repository (or any of the parent directories): .git")
    monkeypatch.setattr(ding.subprocess, "run", raise_outside)
    assert ding.repository_roots() == [tmp_path.resolve()]


def test_queued_sends_prefilters_non_matching_lines(tmp_path, monkeypatch):
    record = tmp_path / "sent.jsonl"
    record.write_text("\n".join([
        json.dumps({"event": "send_attempt", "thread_id": THREAD_ID, "sender": "orc"}),
        json.dumps({"event": "send_result", "thread_id": OTHER_ID, "sender": "orc",
                    "queued_submission_id": "q-other", "client_message_id": "m-other"}),
        json.dumps({"event": "send_result", "thread_id": THREAD_ID, "sender": "orc",
                    "outcome": "started", "client_message_id": "m-no-q"}),
        json.dumps({"event": "send_result", "thread_id": THREAD_ID, "sender": "orc",
                    "queued_submission_id": "q-1", "client_message_id": "m-1"}),
    ]) + "\n", encoding="utf-8")
    parsed = []
    real_loads = ding.json.loads
    monkeypatch.setattr(ding.json, "loads", lambda s, *a, **kw: parsed.append(s) or real_loads(s, *a, **kw))
    assert ding.queued_sends(record, THREAD_ID, "orc") == {"q-1": "m-1"}
    assert len(parsed) == 1


def test_process_snapshot_skips_foreign_uid_cmdline_and_second_stat(tmp_path, monkeypatch):
    monkeypatch.setattr(ding.os, "sysconf", lambda key: 100)
    (tmp_path / "uptime").write_text("1000.00 2000.00\n")
    own = fake_proc_entry(tmp_path, 11, ppid=1, argv=("python", "train.py"))
    foreign = fake_proc_entry(tmp_path, 12, ppid=1, argv=("root-daemon",))
    (foreign / "cmdline").unlink()

    my_uid = ding.os.geteuid()
    real_stat = Path.stat
    real_read_text = Path.read_text
    stat_reads = []

    def fake_stat(self, *args, **kwargs):
        result = real_stat(self, *args, **kwargs)
        if self == foreign:
            return SimpleNamespace(st_uid=my_uid + 1)
        return result

    def spy_read_text(self, *args, **kwargs):
        if self.name == "stat":
            stat_reads.append(self.parent.name)
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", fake_stat)
    monkeypatch.setattr(Path, "read_text", spy_read_text)

    processes = ding.process_snapshot(tmp_path)
    assert set(processes) == {11, 12}
    assert processes[11]["argv"] == ["python", "train.py"]
    assert processes[12] == {"pid": 12, "ppid": 1, "state": "S", "age": 0, "cpu": 0, "argv": [], "uid": my_uid + 1}
    assert stat_reads.count("11") == 2
    assert stat_reads.count("12") == 1


@pytest.fixture
def orca_executor(monkeypatch):
    from dkitchen import orca

    row = {"repo": "example/kitchen", "ticket": 42, "thread_id": THREAD_ID, "host": orca.local_host(),
           "runtime_id": "runtime", "session_id": "local-chat", "worktree_id": "repo-id::/work/issue42",
           "released": True, "pending": False}
    path = orca.executor_path(THREAD_ID)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(row))
    place = {"kind": "chat", "agent": "codex", "hostId": "local", "orcaSessionId": row["session_id"],
             "worktreeId": row["worktree_id"], "state": "done", "title": "Build", "lastAssistantMessage": "Test reply"}
    result = {"kind": "chat", "orcaSessionId": row["session_id"], "places": [place]}
    response = {"ok": True, "result": result, "_meta": {"runtimeId": row["runtime_id"]}}
    calls = []

    def run(argv, **kwargs):
        assert argv == ["orca", "agent", "show", "local-chat", "--environment", "local", "--json"]
        assert kwargs["check"] and kwargs["stderr"] == subprocess.DEVNULL
        assert 0 < kwargs["timeout"] <= 3
        calls.append(kwargs["timeout"])
        return SimpleNamespace(stdout=json.dumps(response))

    monkeypatch.setattr(orca.subprocess, "run", run)
    return SimpleNamespace(row=row, path=path, place=place, result=result, response=response, calls=calls)


@pytest.mark.parametrize("state,released,pending,reason", [
    ("done", True, False, None), ("working", True, False, "working"),
    ("done", False, False, "not released"), ("done", True, True, "pending"),
])
def test_orca_executor_only_clears_a_returned_finished_chat(orca_executor, state, released, pending, reason):
    from dkitchen import orca

    f = orca_executor
    f.path.write_text(json.dumps({**f.row, "released": released, "pending": pending}))
    f.place["state"] = state
    key = ("example/kitchen", 42, THREAD_ID)
    assert list(orca.executor_keys()) == [key]
    status = orca.executor_status(*key)
    assert (status.thread_id, status.state, status.name, status.cwd, status.reply) == (
        THREAD_ID, state, "Build", "/work/issue42", "Test reply")
    assert len(f.calls) == 1
    if reason:
        assert reason in status.blocker
    else:
        assert status.blocker is None


@pytest.mark.parametrize("change", [
    {"repo": "example/other"}, {"ticket": 43}, {"ticket": 42.0}, {"thread_id": OTHER_ID},
    {"host": "remote"}, {"session_id": "--environment"}, {"worktree_id": "repo-id::relative"},
    {"runtime_id": None}, {"released": 1}, {"pending": 0}, {"extra": False},
])
def test_orca_executor_refuses_an_invalid_or_foreign_local_binding(orca_executor, change):
    from dkitchen import orca

    f = orca_executor
    f.path.write_text(json.dumps({**f.row, **change}))
    status = orca.executor_status("example/kitchen", 42, THREAD_ID)
    assert status.state == "unknown" and status.blocker and status.reply is None
    assert not f.calls


def test_orca_executor_refuses_conflicting_local_bindings(orca_executor):
    from dkitchen import orca

    f = orca_executor
    with pytest.raises(ValueError):
        orca.executor_path("../other")
    f.path.write_text('{"released": false,' + json.dumps(f.row)[1:])
    assert orca.executor_status("example/kitchen", 42, THREAD_ID).state == "unknown"
    f.path.write_text(json.dumps(f.row))
    orca.executor_path(OTHER_ID).write_text(json.dumps({**f.row, "thread_id": OTHER_ID}))
    assert "conflicting" in orca.executor_status("example/kitchen", 42, THREAD_ID).blocker
    assert not f.calls


@pytest.mark.parametrize("target,change", [
    ("response", {"_meta": {"runtimeId": "other"}}),
    ("result", {"kind": "terminal"}), ("result", {"orcaSessionId": "other"}), ("result", {"places": []}),
    ("place", {"kind": "terminal"}), ("place", {"agent": "agy"}), ("place", {"hostId": "remote"}),
    ("place", {"server": "another"}), ("place", {"state": None}),
    ("place", {"worktreeId": "other::/work/issue42"}), ("place", {"orcaSessionId": "other"}),
    ("place", {"state": "unavailable"}), ("place", {"mainAgentState": "working"}),
])
def test_orca_executor_hides_unverified_chat_metadata(orca_executor, target, change):
    from dkitchen import orca

    getattr(orca_executor, target).update(change)
    status = orca.executor_status("example/kitchen", 42, THREAD_ID)
    assert status.state == "unknown" and status.blocker and status.reply is None
    assert status.name != "Build" and not status.cwd


def test_orca_executor_limits_chat_queries_to_the_remaining_budget(orca_executor, monkeypatch):
    from dkitchen import orca

    f = orca_executor
    f.result["places"].append(f.place)
    assert orca.executor_status("example/kitchen", 42, THREAD_ID).state == "unknown"
    assert orca.executor_status("example/kitchen", 42, THREAD_ID, deadline=0).state == "unknown"
    assert len(f.calls) == 1

    def timeout(argv, **kwargs):
        assert 0 < kwargs["timeout"] <= 0.5
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"], output="private output")

    monkeypatch.setattr(orca.subprocess, "run", timeout)
    status = orca.executor_status("example/kitchen", 42, THREAD_ID, deadline=orca.time.monotonic() + 0.5)
    assert status.state == "unknown" and "private" not in status.blocker


def test_orca_executor_rechecks_the_local_binding_after_the_query(orca_executor, monkeypatch):
    from dkitchen import orca

    f = orca_executor
    show = orca.subprocess.run

    def reassign(argv, **kwargs):
        f.path.write_text(json.dumps({**f.row, "pending": True}))
        return show(argv, **kwargs)

    monkeypatch.setattr(orca.subprocess, "run", reassign)
    status = orca.executor_status("example/kitchen", 42, THREAD_ID)
    assert status.state == "unknown" and "binding changed" in status.blocker and status.reply is None


@pytest.fixture
def orca_ticket(monkeypatch, orca_executor):
    from dkitchen import config, orca

    fixture = orca_executor
    fixture.comments = [{"body": f"Codex owner: {THREAD_ID}\nCodex session: {THREAD_ID}\nOrca executor: {THREAD_ID}"}]
    monkeypatch.setattr(config, "load", lambda *args: config.Config(root=Path("/work"), repo=fixture.row["repo"]))
    monkeypatch.setattr(ding, "gh_json", lambda argv: {"body": ""})
    monkeypatch.setattr(ding, "gh_records", lambda resource: fixture.comments)
    monkeypatch.setattr(ding, "app_server", lambda *a: pytest.fail("must not connect to a shared App Server"))
    fixture.target = orca.CHAT_PREFIX + THREAD_ID
    return fixture


def test_orca_executor_queries_use_only_the_bound_chat(orca_ticket, capsys):
    f = orca_ticket
    f.place["state"] = "working"
    for target in (["--issue", "42"], ["#42"], ["example/kitchen#42"], [THREAD_ID]):
        assert ding.main(["status", *target]) == 0
        status = json.loads(capsys.readouterr().out)
        assert status["type"] == "working" and status["transport"] == "orca"
    assert ding.main(["read", "--issue", "42"]) == 1
    assert not capsys.readouterr().out
    f.place["state"] = "done"
    assert ding.main(["info", "#42"]) == 0
    info = json.loads(capsys.readouterr().out)
    assert info["id"] == THREAD_ID and info["status"]["blocker"] is None
    assert ding.main(["read", "#42", "--head"]) == 0
    assert capsys.readouterr().out == "Test reply\n"
    f.path.unlink()
    assert ding.main(["status", "#42"]) == 0
    assert json.loads(capsys.readouterr().out)["type"] == "unknown"
    assert ding.main(["read", "#42"]) == 1
    assert not capsys.readouterr().out


def test_orca_executor_history_protects_earlier_owner_without_replacing_current(orca_ticket, monkeypatch):
    f = orca_ticket
    f.comments.insert(0, {"body": f"Codex owner: {THREAD_ID}"})
    f.comments.append({"body": f"Codex owner: {OTHER_ID}"})
    assert ding.issue_session(42) == OTHER_ID
    assert ding.ticket_owners(f.row["repo"], 42) == [f.target, OTHER_ID]
    f.place["state"] = "working"
    monkeypatch.setattr(ding, "socket_candidates", lambda path: ["/test"])
    monkeypatch.setattr(ding, "app_server", lambda path: server_calls(
        lambda *args: {"data": [thread(THREAD_ID, status="notLoaded"), thread(OTHER_ID, status="idle")]}))
    status = ding.inspect_ticket_owners(f.row["repo"], 42, None)
    assert [t["id"] for t in status.idle_codex] == [OTHER_ID]
    assert [t["id"] for t in status.working] == [f.target]


@pytest.mark.parametrize("marker", ["", "invalid", OTHER_ID, THREAD_ID + "\nOrca executor: " + THREAD_ID])
def test_orca_executor_rejects_conflicting_marker(orca_ticket, marker):
    f = orca_ticket
    f.comments[0]["body"] = f"Codex owner: {THREAD_ID}\nOrca executor: {marker}"
    with pytest.raises(ValueError, match="Orca executor"):
        ding.inspect_ticket_owners(f.row["repo"], 42, None)
    assert not f.calls


def test_orca_executor_guards_commands_and_replacement_even_without_mapping(orca_ticket, monkeypatch, tmp_path, capsys):
    f = orca_ticket
    f.path.unlink()
    monkeypatch.setattr(ding.inbox, "current_session", lambda: ("codex", OTHER_ID))
    monkeypatch.setattr(ding, "socket_for_thread", lambda *a: pytest.fail("unexpected socket routing"))
    monkeypatch.setattr(ding, "task_exit_code", lambda *a, **kw: pytest.fail("unexpected job"))
    for command in (["claim", "#42", "--replace"], ["new", "--issue", "42", "--print", "--message", "Go", "--replace"],
                    ["rename", "#42", "--name", "new"],
                    ["run", "#42", "--message", "exit", "--record", str(tmp_path / "job"), "--", "true"]):
        assert ding.main(command) == 1
        assert "Orca" in capsys.readouterr().err
    assert not f.calls


def test_orca_executor_guard_does_not_fall_back_to_a_socket(orca_ticket, capsys):
    f = orca_ticket
    f.path.write_text("corrupt")
    for command in (["send", "--from", "fixture", THREAD_ID, "hello"],
                    ["send", "--from", "fixture", "#42", "hello"]):
        assert ding.main(command) == 1
        assert "read-only" in capsys.readouterr().err
    with pytest.raises(ValueError, match="read-only"):
        ding.wake_socket(THREAD_ID, None, "/hint")
    f.comments = [{"body": f"Codex owner: {THREAD_ID}"}]
    with pytest.raises(ValueError, match="binding"):
        ding.inspect_ticket_owners(f.row["repo"], 42, None)


def test_orca_executor_checks_every_job_until_its_notification_finishes(orca_ticket, tmp_path):
    f = orca_ticket
    record = tmp_path / "job.jsonl"
    def blocker():
        return ding.inspect_ticket_owners(f.row["repo"], 42, None).orca_owners[0].blocker
    with ding.registered_run(THREAD_ID, record) as started:
        ding.append_jsonl(record, {"event": "task_exit", "run_id": started, "thread_id": THREAD_ID, "exit_code": 0})
        with ding.registered_run(THREAD_ID, record) as later:
            ding.append_jsonl(record, {"event": "task_exit", "run_id": later, "thread_id": THREAD_ID, "exit_code": 0})
            ding.append_jsonl(record, {"event": "notification", "run_id": later, "thread_id": THREAD_ID,
                                       "outcome": "started"})
        assert "running" in blocker()
    assert "notify_unknown" in blocker()
    ding.append_jsonl(record, {"event": "notification", "run_id": started, "thread_id": THREAD_ID, "outcome": "started"})
    assert blocker() is None
    ding.run_registry().write_text("{")
    with pytest.raises(ValueError, match="verify Orca executor jobs"):
        blocker()


def test_orca_executor_protects_overlapping_native_copies(orca_executor, tmp_path):
    from dkitchen import copies

    root = tmp_path / "nested"
    root.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    orca_executor.path.write_text(json.dumps({**orca_executor.row, "worktree_id": f"id::{root}"}))
    for path, action in ((tmp_path, "keep"), (root, "keep"), (other, "remove")):
        entry = {"ticket": "example/kitchen#41", "kind": "dir", "path": str(path)}
        assert copies.plan(entry, [entry])[0] == action


@pytest.mark.parametrize("named", [True, False])
def test_orca_executor_board_checks_ticket_before_reading_shared_replies(orca_ticket, monkeypatch, capsys, named):
    f = orca_ticket
    f.path.unlink()
    def call(method, params):
        assert method == "thread/list"
        name = "【#42】worker" if named else "worker"
        return {"data": [thread(THREAD_ID, name=name, status="idle", cwd="/work")]}
    def view(argv):
        assert argv[:3] == ["issue", "view", "42"]
        return {"state": "OPEN", "comments": f.comments}
    def lookup():
        assert not named
        return {f.target: {42}}
    monkeypatch.setattr(ding, "app_server", lambda path: server_calls(call))
    monkeypatch.setattr(ding, "gh_json", view)
    monkeypatch.setattr(ding, "issue_map", lookup)
    monkeypatch.setattr(ding, "claude_rows", lambda *a, **kw: [])
    assert ding.main(["board", "--all", "--socket", "/test.sock"]) == 0
    _, row = capsys.readouterr().out.splitlines()
    assert row.split("\t")[2:5] == ["unknown", "#42", ""]
    assert not f.calls


def test_orca_executor_board_deduplicates_and_keeps_unknown_out_of_idle(orca_ticket, monkeypatch, capsys):
    from dkitchen import watch
    f = orca_ticket
    f.place.update(state="working", title="【#999】wrong name")
    def call(method, params):
        assert method == "thread/list"
        return {"data": [thread(THREAD_ID, status="notLoaded", cwd="/work")]}
    monkeypatch.setattr(ding, "app_server", lambda path: server_calls(call))
    monkeypatch.setattr(ding, "claude_rows", lambda *a, **kw: [])
    for state in ("working", "unknown"):
        if state == "unknown":
            f.place.update(hostId="remote")
        assert ding.main(["board", "--all", "--no-issue-lookup", "--socket", "/test.sock"]) == 0
        table = capsys.readouterr().out
        _, row = table.splitlines()
        assert row.split("\t")[2:5] == [state, "#42", ""]
        assert watch.board_running(table) == {42}

@pytest.fixture
def orca_dispatch(tmp_path, monkeypatch):
    """All state transitions use the real dispatcher. No GitHub, Chat, tmux or socket connections."""
    import os

    from dkitchen import agy, copies, orca, orca_mail, orca_worker

    cwd = ticket_repo(tmp_path)
    monkeypatch.chdir(cwd)
    monkeypatch.delenv("ORCA_AGENT_SESSION_ID", raising=False)
    monkeypatch.delenv("ORCA_STRUCTURED_SESSION", raising=False)
    f = SimpleNamespace(repo="example/project", ticket=42, launches=[], sends=[], waits=[], owners=[], comments=[],
                        result="timed_out", failure="", cwd=cwd, worktree={
                            "host": orca.local_host(), "runtime_id": "runtime",
                            "worktree_id": f"test::{cwd}", "instance_id": "instance"})
    f.path = ding.dispatch_path(f.repo, 42)
    f.brief = ["--cwd", str(cwd), "--name", "probe", "--message", "Write tests"]
    f.argv = ["new", "--via", "orca", "--executor", "codex", "--issue", "42", *f.brief]
    f.intent = lambda: json.loads(f.path.read_text())
    f.mode = "structured"

    def launch(row, spec):
        assert ding.dispatch_record(f.repo, row["ticket"])["phase"] == "launching"
        assert "ding claim example/project#" in spec and "Write tests" not in spec
        f.launches.append((row["executor"], spec))
        f.thread = row["thread_id"]
        f.binding = orca.executor_path(f.thread)
        if f.failure == "lost":
            raise orca.ExecutorError("lost")
        if f.failure == "mismatch":
            raise orca_worker.LaunchError({"dispatchId": "ctx_1", "taskId": "task_1"})
        if f.failure == "replaced":
            f.worktree["instance_id"] = "changed"
        return {"run_id": "run_1", "task_id": "task_1", "dispatch_id": "ctx_1",
                "session_id": "handle", "mode": f.mode, "process_id": "incarnation", "request_id": OTHER_ID,
                "chat_id": "chat" if f.mode == "structured" else None}

    def verify(row, *, caller=False):
        if caller and (os.environ.get("ORCA_AGENT_SESSION_ID") != row["chat_id"]
                       or f.mode == "terminal" and os.environ.get("ORCA_TERMINAL_HANDLE") != "handle"):
            raise orca.ExecutorError("wrong caller")

    def send(binding, text, client_id):
        assert binding["session_id"] == "handle" and binding["dispatch_id"] == "ctx_1"
        assert "brief" not in binding
        f.sends.append((text, client_id))
        if f.failure == "lost":
            raise orca.ExecutorError("lost", request_id=client_id)
        return {"request_id": client_id, "message_id": "msg_1"}

    def wait(binding, request, **kw):
        assert request == f.sends[-1][1] and kw["message"] == f.sends[-1][0]
        f.waits.append(request)
        return {"request_id": request, "message_id": "msg_1", "state": f.result,
                "outcome": "success" if f.result == "done" else None}

    def post(repo, number, body):
        assert f.intent()["phase"] == "claiming"
        assert json.loads(f.binding.read_text())["pending"]
        assert ding.owner_references(body) == [orca.CHAT_PREFIX + f.thread]
        assert not any(value in body for value in ("runtime", str(cwd), "instance", "Write tests", "Codex owner"))
        f.comments.append(body)
        f.owners.append(orca.CHAT_PREFIX + f.thread)
        if f.failure == "post":
            raise ValueError("lost GitHub reply")
        return "fixture"

    def claim(chat="chat"):
        if f.mode == "structured":
            monkeypatch.setenv("ORCA_AGENT_SESSION_ID", chat)
        else:
            monkeypatch.setenv("ORCA_TERMINAL_HANDLE", "handle" if chat == "chat" else "wrong")
        return ding.main(["claim", "example/project#42", "--orca-worker", f.thread])

    f.claim = claim
    monkeypatch.setattr(copies, "shared_main_checkout", lambda path: False)
    monkeypatch.setattr(ding, "ticket_owners", lambda *a: f.owners.copy())
    monkeypatch.setattr(ding, "ticket_body", lambda *a: "")
    monkeypatch.setattr(ding, "ticket_state", lambda *a: "open")
    monkeypatch.setattr(ding, "post_owner", post)
    monkeypatch.setattr(ding, "gh_json", lambda *a: pytest.fail("unexpected gh request"))
    monkeypatch.setattr(ding, "app_server", lambda *a: pytest.fail("unexpected App Server"))
    monkeypatch.setattr(ding, "socket_for_thread", lambda *a: pytest.fail("unexpected socket routing"))
    monkeypatch.setattr(agy, "available", lambda: pytest.fail("unexpected native agy probe"))
    monkeypatch.setattr(orca, "_metadata", lambda *a, **kw: pytest.fail("unexpected Orca invocation"))
    monkeypatch.setattr(orca, "executor_worktree", lambda *a, **kw: f.worktree.copy())
    monkeypatch.setattr(orca_worker, "verify", verify)
    monkeypatch.setattr(orca_worker, "start", launch)
    monkeypatch.setattr(orca_worker, "status", lambda row, **kw: orca.ExecutorStatus(
        f.thread, "working", "test", str(cwd), None, "still working"))
    monkeypatch.setattr(orca_mail, "send", send)
    monkeypatch.setattr(orca_mail, "send_wake", send)
    monkeypatch.setattr(orca_mail, "wait", wait)
    return f


@pytest.fixture
def dispatch_bot(orca_dispatch, monkeypatch):
    from dkitchen import orca

    f = orca_dispatch
    binding = orca.Binding(orca.local_host(), "bot", "home")
    monkeypatch.setenv("ORCA_AGENT_SESSION_ID", "continuation")
    monkeypatch.setattr(orca, "current", lambda: binding)
    monkeypatch.setattr(orca, "verify", lambda bot: binding)
    assert ding.main(["role", "take", "Orchestrator", "--via", "orca-bot", "--bot", "bot"]) == 0
    f.argv = ["new", "--issue", "42", *f.brief]
    return f


@pytest.mark.parametrize("provider", ["CODEX_THREAD_ID", "CLAUDE_CODE_HOST_SESSION_ID", "ANTIGRAVITY_CONVERSATION_ID"])
def test_new_defaults_to_worker_for_standing_bot_even_with_native_id(dispatch_bot, monkeypatch, provider):
    f = dispatch_bot
    monkeypatch.setenv(provider, THREAD_ID)
    assert ding.main(f.argv) == 0
    assert [agent for agent, _ in f.launches] == ["codex"]


@pytest.mark.parametrize("config_via,override", [("orca", None), ("native", "orca")])
def test_orca_route_and_executor_defaults_are_independent(orca_dispatch, config_via, override):
    f = orca_dispatch
    (f.cwd / ".dkitchen.toml").write_text(
        f'repo = "example/project"\n[executor]\nvia = "{config_via}"\ndefault = "agy"\n')
    flags = ["--via", override] if override else []
    assert ding.main(["new", *flags, "--issue", "42", *f.brief]) == 0
    assert [agent for agent, _ in f.launches] == ["agy"]


def test_auto_overrides_native_kitchen_from_bot(dispatch_bot, capsys):
    f = dispatch_bot
    (f.cwd / ".dkitchen.toml").write_text(
        'repo = "example/project"\n[executor]\nvia = "native"\ndefault = "claude"\n')
    assert ding.main(f.argv) == 0
    assert "Claude Code session" in capsys.readouterr().err and not f.launches
    assert ding.main([*f.argv, "--via", "auto", "--executor", "codex"]) == 0
    assert [agent for agent, _ in f.launches] == ["codex"]


@pytest.mark.parametrize("flags", [[], ["--via", "auto"], ["--via", "native"]])
def test_native_caller_ignores_another_sessions_standing_bot(dispatch_bot, monkeypatch, capsys, flags):
    f = dispatch_bot
    monkeypatch.delenv("ORCA_AGENT_SESSION_ID")
    monkeypatch.setenv("CLAUDE_CODE_HOST_SESSION_ID", THREAD_ID)
    if flags:
        (f.cwd / ".dkitchen.toml").write_text('repo = "example/project"\n[executor]\nvia = "orca"\n')
    assert ding.main([*f.argv, "--executor", "claude", *flags]) == 0
    assert "Claude Code session" in capsys.readouterr().err and not f.launches


@pytest.mark.parametrize("mapping", ['code = "example/code"', 'code_repositories = ["example/code"]'])
def test_auto_uses_split_kitchen_role_and_code_worktree(dispatch_bot, monkeypatch, mapping):
    from dkitchen import kitchens

    f = dispatch_bot
    kitchen = f.cwd / "kitchen"
    kitchen.mkdir()
    (kitchen / ".dkitchen.toml").write_text(
        f'repo = "example/project"\n{mapping}\n[executor]\ndefault = "claude"\n')
    kitchens.write({"example/code": kitchens.Entry(kitchen=kitchen, code=f.cwd)})
    monkeypatch.setattr(kitchens, "origin", lambda path: "example/code" if path == f.cwd else None)
    monkeypatch.setattr(kitchens, "main_checkout", lambda path: f.cwd)
    monkeypatch.chdir(kitchen)
    assert ding.main(f.argv) == 0
    assert [agent for agent, _ in f.launches] == ["claude"]
    row = f.intent()
    assert row["repo"] == f.repo and row["cwd"] == str(f.cwd)
    assert str(kitchen / "AGENTS.md") in row["brief"]
    monkeypatch.chdir(f.cwd)
    assert f.claim() == 0
    assert len(f.comments) == 1


@pytest.mark.parametrize("marker", ["ORCA_AGENT_SESSION_ID", "ORCA_STRUCTURED_SESSION", "ORCA_TERMINAL_HANDLE"])
def test_auto_refuses_unknown_orca_caller_before_opening_ticket(orca_dispatch, monkeypatch, capsys, marker):
    from dkitchen import orca

    f = orca_dispatch
    monkeypatch.setenv(marker, "unverified")
    monkeypatch.setattr(orca, "current", lambda: orca.Binding(orca.local_host(), "unregistered", "home"))
    args = ["new", "--parent", "41", *f.brief]
    assert ding.main(args) == 1
    assert "--via" in capsys.readouterr().err and not f.launches
    assert ding.main(["new", "--via", "native", "--executor", "claude", "--issue", "42", *f.brief]) == 0
    assert "Claude Code session" in capsys.readouterr().err


def test_auto_does_not_route_a_bot_from_another_kitchen(dispatch_bot, capsys):
    f = dispatch_bot
    (f.cwd / ".dkitchen.toml").write_text('repo = "other/kitchen"\n')
    assert ding.main(f.argv) == 1
    assert "standing role" in capsys.readouterr().err and not f.launches


def test_auto_refuses_bot_holding_multiple_roles(dispatch_bot, capsys):
    assert ding.main(["role", "take", "Designer", "--via", "orca-bot", "--bot", "bot"]) == 0
    assert ding.main(dispatch_bot.argv) == 1
    assert "standing role" in capsys.readouterr().err and not dispatch_bot.launches


def test_auto_does_not_fall_back_when_orca_is_unavailable(dispatch_bot, monkeypatch, capsys):
    from dkitchen import orca

    def down():
        raise ValueError("Local Orca CLI is unavailable")

    monkeypatch.setattr(orca, "current", down)
    assert ding.main([*dispatch_bot.argv, "--executor", "claude"]) == 1
    captured = capsys.readouterr()
    assert "unavailable" in captured.err and "Write tests" not in captured.out
    assert not dispatch_bot.launches


def assert_worker_wait_instructions(spec):
    assert "keep waiting" in spec
    assert all(gate in spec for gate in ("review", "approval", "decision", "CI", "long-running job"))
    assert "end only this turn" in spec and "keep the Dispatch open" in spec
    assert "Do not send `worker_done` while waiting" in spec and "Resume when notified" in spec
    assert "Send `worker_done` exactly once" in spec
    assert "`--outcome succeeded` only when the whole assignment is complete" in spec
    assert "`--outcome failed` only when the assignment has ended in a definitive failure" in spec


@pytest.mark.parametrize("executor", ["codex", "claude", "agy"])
@pytest.mark.parametrize("mode", ["structured", "terminal"])
@pytest.mark.parametrize("main", [False, True])
def test_orca_dispatch_shares_brief_only_with_verified_worker(orca_dispatch, monkeypatch, capsys, executor, mode, main):
    from dkitchen import copies

    f = orca_dispatch
    if main:
        monkeypatch.setattr(copies, "shared_main_checkout", lambda path: True)
        f.worktree["shared_main"] = True
    f.mode = mode
    f.argv[4] = executor
    assert ding.main(f.argv) == 0
    assert capsys.readouterr().out == "dispatch:ctx_1\n"
    assert f.launches[0][0] == executor and f.path.stat().st_mode & 0o777 == 0o600
    assert_worker_wait_instructions(f.launches[0][1])
    assert f.claim("other") == 1
    assert not f.comments and "Write tests" not in capsys.readouterr().out
    assert f.claim() == 0
    assert "Write tests" in capsys.readouterr().out
    assert ding.calling_executor()["dispatch_id"] == "ctx_1"
    assert [e["path"] for e in copies.entries()] == ([] if main else [str(f.cwd)])
    assert "brief" not in json.loads(f.binding.read_text())
    assert len(f.comments) == 1 and not f.sends
    assert ding.main(["claim", "43"]) == 1


def test_orca_new_issue_serializes_two_dispatchers_and_guards_the_unclaimed_worktree(orca_dispatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from dkitchen import orca

    f = orca_dispatch
    sync = threading.Barrier(2)

    def new(_):
        sync.wait(timeout=5)
        return ding.main(f.argv)

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(new, [0, 1])) == [0, 1]
    assert len(f.launches) == 1 and not f.sends and not f.comments
    assert f.intent()["phase"] == "sent"
    assert orca.protects_copy(f.cwd) and orca.protects_copy(f.cwd.parent)
    assert ding.main(["close", "42"]) == 1
    assert ding.main(["new", "--issue", "42", "--print", "--replace", "--message", "replace"]) == 1
    assert ding.main(["relay", "42", "--to", "claude:other", "--message", "replace"]) == 1
    assert not ding.inbox.take("other")


@pytest.mark.parametrize("failure", ["lost", "mismatch", "replaced"])
def test_orca_new_issue_never_launches_twice_after_lost_response(orca_dispatch, failure):
    f = orca_dispatch
    f.failure = failure
    assert ding.main(f.argv) == 1
    assert not f.sends and not f.comments
    f.failure = ""
    assert ding.main([*f.argv[:-1], "a different assignment"]) == 1
    assert f.intent()["phase"] == "unconfirmed"
    if failure == "mismatch":
        assert f.intent()["dispatch_id"] == "ctx_1"
    assert ding.main(f.argv) == f.claim() == 1
    assert len(f.launches) == 1 and not f.sends and not f.comments
    assert ding.main(["relay", "42", "--to", "claude:other", "--message", "replace"]) == 1


@pytest.mark.parametrize("option", [["--replace"], ["--socket", "/test.sock"], ["--print"], ["--model", "other"],
                                    ["--project", "other"]])
def test_orca_new_issue_rejects_unsupported_options(orca_dispatch, option):
    f = orca_dispatch
    assert ding.main([*f.argv, *option]) == 1
    assert ding.main(["new", "--executor", "codex", "--via", "orca", "--parent", "42", "--message", "go"]) == 1
    assert not f.path.exists() and not f.launches


def test_auto_parent_opens_and_dispatches_only_the_child(dispatch_bot, monkeypatch, capsys):
    f = dispatch_bot
    created = []

    def create(repo, parent, title, body):
        created.append((repo, parent, title, body))
        return 42

    monkeypatch.setattr(ding, "create_sub_issue", create)
    monkeypatch.setattr(ding, "ticket_body", lambda repo, n: "Depends on: #40" if n == 41 else "")
    args = ["new", "--parent", "41", "--title", "Child", *f.brief]
    assert ding.main(args) == 1
    assert not created and not f.launches
    args += ["--deps-open", "independent"]
    assert ding.main(args) == 0
    body = "Parent: #41\n\nDependencies still open at dispatch: example/project#40. Reason: independent"
    assert created == [(f.repo, 41, "Child", body)]
    assert f.intent()["name"] == "【#42】probe" and f.intent()["deps_open"] is None
    assert "ding claim example/project#42 --orca-worker" in f.launches[0][1]
    assert_worker_wait_instructions(f.launches[0][1])
    assert not ding.dispatch_record(f.repo, 41)
    assert ding.main(args) == 1
    assert len(created) == len(f.launches) == 1
    assert f.claim() == 0
    assert "Write tests" in capsys.readouterr().out


@pytest.mark.parametrize("failure", ["not_root", "unrecognized", "options", "handoff"])
def test_auto_parent_preflights_before_creating_child(dispatch_bot, monkeypatch, failure):
    from dkitchen import copies, orca, roles

    f = dispatch_bot
    args = ["new", "--parent", "41", *f.brief]
    if failure == "not_root":
        def not_root(cwd):
            raise ValueError("Not a checkout root")
        monkeypatch.setattr(copies, "shared_main_checkout", not_root)
    elif failure == "unrecognized":
        def missing(cwd, **kwargs):
            raise orca.ExecutorError("unrecognized worktree")
        monkeypatch.setattr(orca, "executor_worktree", missing)
    elif failure == "options":
        args += ["--print"]
    else:
        def handoff(*args):
            record = roles.holder("Orchestrator", f.repo)
            ding.append_jsonl(roles.registry(f.repo), dict(record, generation=2))
            return ""
        monkeypatch.setattr(ding, "ticket_body", handoff)
    assert ding.main(args) == 1
    assert not f.launches and not f.path.exists()


@pytest.mark.parametrize("changed", ["worktree", "holder"])
def test_orca_parent_rechecks_worktree_and_role_before_launch(dispatch_bot, monkeypatch, capsys, changed):
    from dkitchen import roles

    f = dispatch_bot

    def create(*args):
        if changed == "worktree":
            f.worktree["instance_id"] = "another"
        else:
            record = roles.holder("Orchestrator", f.repo)
            ding.append_jsonl(roles.registry(f.repo), dict(record, generation=2))
        return 42

    monkeypatch.setattr(ding, "create_sub_issue", create)
    assert ding.main(["new", "--parent", "41", *f.brief]) == 1
    assert not f.launches and not f.path.exists()
    assert ("#42" if changed == "worktree" else "changed hands") in capsys.readouterr().err


@pytest.mark.parametrize("main", [False, True])
def test_orca_parent_lost_launch_does_not_dispatch_or_open_another_child(dispatch_bot, monkeypatch, capsys, main):
    from dkitchen import copies

    f = dispatch_bot
    if main:
        monkeypatch.setattr(copies, "shared_main_checkout", lambda path: True)
        f.worktree["shared_main"] = True
    created = []
    monkeypatch.setattr(ding, "create_sub_issue", lambda *args: created.append(args) or 42)
    f.failure = "lost"
    args = ["new", "--parent", "41", *f.brief]
    assert ding.main(args) == 1
    assert "unconfirmed" in capsys.readouterr().err
    assert ding.main(args) == 1
    assert f.intent()["phase"] == "unconfirmed" and len(created) == len(f.launches) == 1


def test_orca_parent_concurrent_dispatchers_create_only_one_child(dispatch_bot, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    f = dispatch_bot
    created = []
    monkeypatch.setattr(ding, "create_sub_issue", lambda *args: created.append(args) or 42)
    sync = threading.Barrier(2)

    def dispatch(_):
        sync.wait(timeout=5)
        return ding.main(["new", "--parent", "41", *f.brief])

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(dispatch, [0, 1])) == [0, 1]
    assert len(created) == len(f.launches) == 1


def test_orca_parent_reports_child_after_attachment_timeout(dispatch_bot, monkeypatch, capsys):
    f = dispatch_bot

    def gh(argv):
        if argv[1].endswith("/sub_issues"):
            raise subprocess.TimeoutExpired("gh", 60)
        return {"number": 42, "id": 9000}

    monkeypatch.setattr(ding, "gh_json", gh)
    assert ding.main(["new", "--parent", "41", *f.brief]) == 1
    assert "--issue 42" in capsys.readouterr().err
    assert not f.path.exists() and not f.launches


def test_orca_assignment_mismatch_blocks_claim(orca_dispatch):
    f = orca_dispatch
    assert ding.main(f.argv) == 0
    f.path.write_text(json.dumps(dict(f.intent(), brief="another brief")))
    assert f.claim() == 1 and not f.comments


def test_orca_worktree_is_reserved_across_tickets(orca_dispatch):
    f = orca_dispatch
    assert ding.main(f.argv) == 0
    f.argv[6] = "43"
    assert ding.main(f.argv) == 1
    assert len(f.launches) == 1 and not ding.dispatch_record(f.repo, 43)


def test_orca_claim_reconciles_a_lost_owner_response_without_reposting(orca_dispatch):
    f = orca_dispatch
    assert ding.main(f.argv) == 0
    f.failure = "post"
    assert f.claim() == 1
    assert f.intent()["phase"] == "claiming" and json.loads(f.binding.read_text())["pending"]
    assert f.claim(OTHER_ID) == 1
    assert f.claim() == f.claim() == 0
    assert f.intent()["phase"] == "claimed" and not json.loads(f.binding.read_text())["pending"]
    assert len(f.comments) == 1
    assert ding.main(f.argv) == 1
    assert not f.sends


def test_orca_run_preserves_exit_and_checks_only_the_original_request(orca_dispatch, monkeypatch):
    f = orca_dispatch
    assert ding.main(f.argv) == f.claim() == 0
    job = f.cwd / "run.jsonl"
    commands = []
    monkeypatch.setattr(ding, "task_exit_code", lambda cmd, **kw: (commands.append(cmd) or 7, None))
    f.failure = "lost"
    assert ding.main(["run", f.thread, "--record", str(job), "--message", "update", "--", "task"]) == 7
    exited, notification = map(json.loads, job.read_text().splitlines())
    assert exited["exit_code"] == 7 and notification["outcome"] == "unknown"
    assert notification["request_id"] == f.sends[-1][1] and notification["client_message_id"] == exited["client_message_id"]
    run, = ding.registered_runs()
    assert ding.run_state(run, strict=True) == "notify_unknown"
    f.result = "done"
    assert ding.main(["delivery", exited["client_message_id"], "--record", str(job)]) == 0
    assert ding.run_state(run, strict=True) == "exited(7)"
    assert commands == [["task"]] and len(f.sends) == 1

def test_orca_release_waits_for_reply_and_keeps_worktree(orca_dispatch, monkeypatch, capsys):
    from dkitchen import orca

    f = orca_dispatch
    assert ding.main(f.argv) == f.claim() == 0
    assert ding.main(["send", f.thread, "--from", "Verifier", "check"]) == 0
    before = json.loads(f.binding.read_text())
    chat = orca.ExecutorStatus(f.thread, "done", "test", str(f.cwd), None, orca.HANDBACK_REQUIRED)
    monkeypatch.setattr(orca, "executor_status", lambda *args, **kwargs: chat)
    monkeypatch.setattr(subprocess, "run", lambda argv, **kw: subprocess.CompletedProcess(argv, 0, "", ""))
    assert ding.main(["release", "42"]) == 1
    assert "ding delivery" in capsys.readouterr().err
    assert json.loads(f.binding.read_text()) == before
    f.result = "done"
    assert ding.main(["delivery", f.sends[-1][1]]) == 0
    assert ding.main(["release", "42"]) == ding.main(["release", "42"]) == 0
    assert json.loads(f.binding.read_text()) == dict(before, released=True)
    assert orca.protects_copy(f.cwd) and len(f.sends) == len(f.launches) == 1


def test_orca_run_rejects_another_ticket_and_session_before_starting(orca_dispatch, monkeypatch):
    f = orca_dispatch
    assert ding.main(f.argv) == f.claim() == 0
    monkeypatch.setattr(ding, "task_exit_code", lambda *a, **kw: pytest.fail("unexpected job"))
    with pytest.raises(ValueError, match="different ticket"):
        ding.executor_route(f.thread, "example/other#42")
    row = json.loads(f.binding.read_text())
    f.binding.write_text(json.dumps(dict(row, session_id="substituted")))
    assert ding.main(["run", f.thread, "--record", str(f.cwd / "log"), "--message", "go", "--", "job"]) == 1
    assert not ding.registered_runs()


def test_orca_release_cannot_clear_a_different_dispatch(orca_dispatch):
    f = orca_dispatch
    assert ding.main(f.argv) == f.claim() == 0
    changed = dict(f.intent(), dispatch_id="different")
    f.path.write_text(json.dumps(changed))
    assert ding.main(["release", "42"]) == 1
    assert f.intent() == changed and not json.loads(f.binding.read_text())["released"]


def test_orca_worker_refusal_and_unknown_handoff_have_distinct_release_effects(orca_dispatch, monkeypatch):
    from dkitchen import orca, orca_mail

    f = orca_dispatch
    assert ding.main(f.argv) == f.claim() == 0
    cmd = ["send", f.thread, "--from", "Verifier", "update"]
    f.failure = "lost"
    assert ding.main(cmd) == 1
    lost = f.sends[-1][1]
    assert ding.outstanding_messages(f.intent()) == {lost}

    def refuse(*args):
        raise orca.HandoffRefused("busy")

    monkeypatch.setattr(orca_mail, "send", refuse)
    assert ding.main(cmd) == 1
    refused = json.loads(ding.sent_log().read_text().splitlines()[-1])["client_message_id"]
    assert ding.check_delivery(refused, ding.sent_log(), None) == {"state": "refused"}
    assert ding.outstanding_messages(f.intent()) == {lost}
    f.result = "done"
    assert ding.main(["delivery", lost]) == 0
    assert len(f.sends) == 1 and not ding.outstanding_messages(f.intent())


def test_orca_claimed_worker_launch_routes_back_to_dispatch(orca_dispatch, monkeypatch, capsys):
    f = orca_dispatch
    f.mode = "terminal"
    f.argv[4] = "agy"
    assert ding.main(f.argv) == f.claim() == 0
    calls = []

    def run(argv, **kw):
        if argv[:2] == ["git", "rev-parse"]:
            return subprocess.CompletedProcess(argv, 0, str(f.cwd), "")
        assert Path(argv[0]).name == "tmux"
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(ding.shutil, "which", lambda *_: "/bin/tmux")
    monkeypatch.setattr(ding, "prune_launch_logs", lambda *args: None)
    assert ding.main(["launch", "job", "--", "example"]) == 0
    assert "keep this Worker dispatch open" in capsys.readouterr().err
    assert len(calls) == 1
    command = calls[0][-1]
    assert "unset ORCA_AGENT_SESSION_ID ORCA_TERMINAL_HANDLE" in command
    assert f"run {f.thread}" in command and "--orca-pin" in command
    assert "CODEX_THREAD_ID=" not in " ".join(calls[0])


def test_orca_bootstrap_never_falls_through_to_native_claim(orca_dispatch, monkeypatch):
    f = orca_dispatch
    assert ding.main(f.argv) == 0
    spec = f.launches[0][1]
    command = shlex.split(spec.split("`")[1])
    assert command == ["ding", "claim", "example/project#42", "--orca-worker", f.thread]
    monkeypatch.setenv("ORCA_TERMINAL_HANDLE", "some-terminal")
    monkeypatch.setenv("CODEX_THREAD_ID", THREAD_ID)
    monkeypatch.setattr(ding, "claim_native", lambda *args: pytest.fail("native claim"))
    assert ding.main([*command[1:-1], OTHER_ID]) == 1
    monkeypatch.setenv("XDG_STATE_HOME", str(f.cwd / "other-state"))
    assert ding.main(command[1:]) == 1
    assert not f.comments


@pytest.mark.parametrize("provider, variable", [
    ("codex", "CODEX_THREAD_ID"), ("claude", "CLAUDE_CODE_SESSION_ID"), ("agy", "ANTIGRAVITY_CONVERSATION_ID"),
])
def test_orca_worker_signs_with_provider_id_but_routes_by_dispatch(orca_dispatch, monkeypatch, provider, variable):
    from dkitchen import orca

    f = orca_dispatch
    f.argv[4] = provider
    assert ding.main(f.argv) == 0
    monkeypatch.setenv(variable, OTHER_ID)
    assert f.claim() == 0
    assert f"{provider.capitalize()} session: {OTHER_ID}" in f.comments[0]
    assert ding.owner_references(f.comments[0]) == [orca.CHAT_PREFIX + f.thread]
    assert ding.calling_executor()["thread_id"] == f.thread
