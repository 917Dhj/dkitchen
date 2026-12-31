import json
import shlex
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest

from dkitchen import orca, orca_bridge
from dkitchen.config import state_root


@pytest.fixture
def bridge(tmp_path, monkeypatch):
    cwd = tmp_path.resolve() / "checkout ; 'quoted'"
    cwd.mkdir()
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state ' $()"))
    thread = str(uuid4())
    binding = {"host": orca.local_host(), "runtime_id": "local-runtime", "worktree_id": f"repo::{cwd}",
               "instance_id": "one", "cwd": str(cwd), "name": "demo", "executor": "agy", "thread_id": thread}
    root = state_root() / "orca" / "bridges" / thread
    terminal = {"executionHostId": "local", "handle": "term_control", "worktreeId": binding["worktree_id"]}
    return binding, root, terminal


@pytest.mark.parametrize("main", [False, True])
def test_outside_launch_returns_before_worker_finishes_and_never_replays(bridge, monkeypatch, tmp_path, main):
    binding, root, terminal = bridge
    cwd = Path(binding["cwd"])
    if main:
        binding["shared_main"] = True
        (cwd / "main").touch()
    spec = "claim 'ticket' \n $(untrusted)"
    binding["assignment"] = "do not copy"
    (cwd / "dkitchen.py").write_text("raise AssertionError('checkout shadowed dkitchen')")
    fake = tmp_path / "orca"
    fake.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} -IB fake.py \"$@\"\n")
    fake.chmod(0o700)
    (cwd / "fake.py").write_text('''
import json, os, sys, time
from pathlib import Path
assert os.environ["XDG_STATE_HOME"] == os.environ["EXPECTED_STATE_HOME"]
args = sys.argv[1:]
assert "--from" not in args
assert args[args.index("--environment")+1] == "local" and "--json" in args
verb = args[1]
if args[:2] == ["worktree", "show"]:
    result = {"worktree": dict(id=f"repo::{Path.cwd()}", path=str(Path.cwd()), instanceId="one",
              hostId="local", isMainWorktree=Path("main").exists(), isBare=False, isArchived=False, repoId="repo")}
elif verb == "run-current":
    result = dict(run=None)
elif verb == "worker-start":
    assert args[args.index("--worktree")+1] == f"path:{Path.cwd()}"
    assert args[args.index("--agent")+1] == "antigravity"
    with open("started", "x") as f:
        f.write(sys.stdin.read())
    result = json.loads(Path("start.json").read_text())
elif verb == "check":
    assert "--wait" in args and args[args.index("--types")+1] == "worker_done"
    for i in range(500):
        if Path("finished").exists(): break
        time.sleep(0.01)
    else: raise AssertionError("parent waited for Worker completion")
    result = json.loads(Path("check.json").read_text())
else:
    raise AssertionError(args)
print(json.dumps({"ok": True, "result": result, "_meta": {"runtimeId": "local-runtime"}}))
''')
    launch = {"runId": "run_a", "taskId": "task_a", "dispatchId": "ctx_a", "stage": "input_accepted",
              "state": "ready", "keptOpen": True, "turnStart": "observed", "mode": {"mode": "terminal"},
              "run": {"id": "run_a", "created": True}, "mutation": {"requestId": str(uuid4()), "replayed": False},
              "launch": {"requested": {"agent": "antigravity"}, "effective": {"agent": "antigravity"}},
              "effects": [{"kind": "worktree", "id": binding["worktree_id"], "action": "reused"},
                          {"kind": "terminal", "id": "term_worker", "role": "agent", "action": "created"},
                          {"kind": "dispatch_input", "id": "term_worker", "role": "agent", "state": "accepted"}]}
    (cwd / "start.json").write_text(json.dumps(launch))
    message = {"type": "worker_done", "run_id": "run_a", "from_handle": "term_worker", "to_handle": "run:run_a",
               "id": "msg_1", "body": "private reply",
               "payload": json.dumps({"dispatchId": "ctx_a", "taskId": "task_a", "outcome": "succeeded"})}
    (cwd / "check.json").write_text(json.dumps({"runId": "run_a", "messages": [message]}))
    processes = []

    def create(*args, runtime_id, timeout):
        assert args[:2] == ("terminal", "create") and runtime_id == binding["runtime_id"]
        assert args[args.index("--worktree") + 1] == f"path:{cwd}"
        command = args[args.index("--command") + 1]
        assert "untrusted" not in command and "do not copy" not in command
        env = {"PATH": str(tmp_path), "ORCA_TERMINAL_HANDLE": terminal["handle"], "PYTHONPATH": str(cwd),
               "EXPECTED_STATE_HOME": str(state_root().parent.resolve())}
        processes.append(subprocess.Popen(["/bin/sh", "-c", command], env=env, cwd=cwd))
        return {"terminal": terminal}, runtime_id

    monkeypatch.setattr(orca, "_metadata", create)
    try:
        assert orca_bridge.start(binding, spec) == launch
        assert not (root / "done.json").exists()
        assert (cwd / "started").read_text() == spec
        assert "do not copy" not in (root / "permit.json").read_text()
        assert root.stat().st_mode & 0o077 == 0
        assert all(path.stat().st_mode & 0o077 == 0 for path in root.iterdir())
        with pytest.raises(ValueError, match="already"):
            orca_bridge.start(binding, spec)
        with pytest.raises(FileExistsError):
            orca_bridge._run(str(root))
        assert len(processes) == 1
    finally:
        (cwd / "finished").touch()
        for child in processes:
            assert child.wait(timeout=10) == 0
    done = (root / "done.json").read_text()
    assert json.loads(done)["message"] == "msg_1"
    assert "private reply" not in done


@pytest.mark.parametrize("fault", ["worktree", "host", "handle", "cwd", "timeout"])
def test_coordinator_permit_requires_matching_identity(bridge, monkeypatch, fault):
    binding, root, terminal = bridge

    def create(*args, **kw):
        if fault == "timeout":
            raise ValueError("unknown")
        if fault == "host":
            terminal["executionHostId"] = "remote"
        if fault == "worktree":
            terminal["worktreeId"] = "other"
        ready = {"handle": "term_other" if fault == "handle" else terminal["handle"],
                 "cwd": "/" if fault == "cwd" else binding["cwd"]}
        (root / "ready.json").write_text(json.dumps(ready))
        return {"terminal": terminal}, kw["runtime_id"]

    monkeypatch.setattr(orca, "_metadata", create)
    with pytest.raises(ValueError):
        orca_bridge.start(binding, "preamble")
    assert not (root / "permit.json").exists()
    with pytest.raises(ValueError, match="already"):
        orca_bridge.start(binding, "preamble")


@pytest.mark.parametrize("fault", ["bound", "expired", "agent", "late", "wrong-handle", "joined"])
def test_unverified_terminal_never_accepts(bridge, monkeypatch, fault):
    from dkitchen import orca_worker

    binding, root, terminal = bridge
    root.mkdir(parents=True)
    monkeypatch.chdir(binding["cwd"])
    monkeypatch.setenv("ORCA_TERMINAL_HANDLE", terminal["handle"])
    if fault == "agent":
        monkeypatch.setenv("ORCA_AGENT_SESSION_ID", "not-a-coordinator")
    if fault == "late":
        receive = orca_bridge._receive
        monkeypatch.setattr(orca_bridge, "_receive", lambda path, seconds: receive(path, 0))
    permit = {"binding": binding, "handle": "term_other" if fault == "wrong-handle" else terminal["handle"],
              "expires": 0 if fault == "expired" else 10**20, "text": "preamble", "client_id": None}
    (root / "permit.json").write_text(json.dumps(permit))
    monkeypatch.setattr(orca, "_check_worktree", lambda _: Path.cwd())
    current = {"run": {"id": "old"} if fault == "bound" else None}
    monkeypatch.setattr(orca, "_metadata", lambda *a, **kw: (current, "local-runtime"))

    def launch(binding, spec):
        assert fault == "joined"
        return {"run": {"created": False}}

    monkeypatch.setattr(orca_worker, "start_here", launch)
    orca_bridge._run(str(root))
    if fault != "agent":
        assert json.loads((root / "receipt.json").read_text()) == {"result": None}


def test_bridge_handoff_uses_fresh_terminal_once_for_each_client_id(bridge, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    from dkitchen import orca_mail, orca_worker

    binding, root, terminal = bridge
    binding["dispatch_id"] = "ctx_worker"
    monkeypatch.chdir(binding["cwd"])
    monkeypatch.setenv("ORCA_TERMINAL_HANDLE", terminal["handle"])
    monkeypatch.setattr(orca, "_check_worktree", lambda _: Path.cwd())
    monkeypatch.setattr(orca_worker, "start_here", lambda *a: pytest.fail("started a new worker"))
    children, sent = [], []

    def metadata(*args, runtime_id, **kw):
        if args[:2] == ("terminal", "create"):
            command = shlex.split(args[args.index("--command") + 1])
            children.append(pool.submit(orca_bridge._run, command[-1]))
            return {"terminal": terminal}, runtime_id
        assert args[:2] == ("orchestration", "run-current")
        return {"run": None}, runtime_id

    def send_here(row, text, client_id, *, wake, permitted):
        assert not wake
        sent.append((row, text, client_id))
        return {"message_id": "msg_a", "request_id": client_id}

    monkeypatch.setattr(orca, "_metadata", metadata)
    monkeypatch.setattr(orca_mail, "send_here", send_here)
    with ThreadPoolExecutor(max_workers=1) as pool:
        for _ in range(2):
            client = str(uuid4())
            assert orca_bridge.send(binding, "private handoff", client)["request_id"] == client
            assert sent[-1] == (binding, "private handoff", client)
            children[-1].result(timeout=1)
            assert "private handoff" not in (root / client / "permit.json").read_text()
            with pytest.raises(ValueError, match="already"):
                orca_bridge.send(binding, "private handoff", client)
    assert len(sent) == len(children) == 2


@pytest.mark.parametrize("outcome", [
    "delivered", "long_turn", "unreachable", "revoked", "lost", "preflight",
    "expired", "moved", "bound", "self", "revoked_at_verify",
    "probe_recovered", "probe_exhausted", "preflight_exhausted", "preflight_recovered",
    "probe_restart", "preflight_restart", "admission_restart", "send_restart",
])
def test_job_wake_reuses_one_bridge_terminal_and_propagates_the_receipt(bridge, monkeypatch, outcome):
    from concurrent.futures import ThreadPoolExecutor

    from dkitchen import ding, orca_mail, orca_worker

    binding, root, terminal = bridge
    binding.update(dispatch_id="ctx_worker", run_id="run_a", session_id="term_worker")
    if outcome == "self":
        terminal["handle"] = binding["session_id"]
    preflight = outcome in {"preflight", "expired", "moved", "bound", "self", "revoked_at_verify", "admission_restart"}
    client, message = str(uuid4()), "private wake"
    monkeypatch.chdir(binding["cwd"])
    monkeypatch.delenv("ORCA_AGENT_SESSION_ID", raising=False)
    monkeypatch.delenv("ORCA_TERMINAL_HANDLE", raising=False)
    children, sent, sleeps = [], [], []

    def worktree(row):
        if outcome == "moved" and children:
            raise orca.ExecutorError("checkout changed")
        return Path.cwd()

    monkeypatch.setattr(orca, "_check_worktree", worktree)
    checks = []

    def transient(stage):
        if outcome == stage + "_restart":
            checks.append(stage)
            if len(checks) == 1:
                raise orca.ProbeUnavailable("private details")
            raise orca.RuntimeChanged()
        if outcome.startswith(stage + "_") and outcome.endswith(("exhausted", "recovered")):
            checks.append(stage)
            if len(checks) <= 3 or outcome.endswith("exhausted"):
                raise orca.ProbeUnavailable("private details")

    def route(thread):
        transient("probe" if sent else "preflight")
        return binding.copy()

    monkeypatch.setattr(ding, "executor_route", route)
    receive = orca_bridge._receive

    def bounded_receive(path, seconds, *, follow_busy=False):
        if path.name == "receipt.json":
            assert follow_busy
        result = receive(path, min(seconds, 3), follow_busy=follow_busy)
        if path.name == "permit.json" and outcome == "expired":
            result["expires"] = 0
        return result

    def verify(row, **kw):
        if children:
            transient("preflight")
        if children and outcome == "preflight":
            raise orca.ExecutorError("settled")
        if children and outcome == "revoked_at_verify":
            ding.save_dispatch(root / client / "permit.json", {"expired": True})

    def pause(seconds):
        sleeps.append(seconds)
        if outcome == "revoked":
            ding.save_dispatch(root / client / "permit.json", {"expired": True})

    def metadata(*args, runtime_id, **kw):
        if args[:2] == ("terminal", "create"):
            monkeypatch.setenv("ORCA_TERMINAL_HANDLE", terminal["handle"])
            command = shlex.split(args[args.index("--command") + 1])
            children.append(pool.submit(orca_bridge._run, command[-1]))
            return {"terminal": terminal}, runtime_id
        if args[1] == "run-current":
            if outcome == "admission_restart":
                raise orca.RuntimeChanged()
            return {"run": {"id": "old"} if outcome == "bound" else None}, runtime_id
        if args[1] == "send":
            assert args[args.index("--delivery") + 1] == "immediate"
            assert args[args.index("--thread-id") + 1] == client
            assert args[args.index("--to") + 1] == "dispatch:ctx_worker"
            assert kw["input_text"] == message
            sent.append(args)
            if len(sent) <= (25 if outcome == "long_turn" else 1):
                raise orca.HandoffRefused("recipient_busy", hold="busy")
            if outcome == "unreachable":
                raise orca.HandoffRefused("recipient_unreachable")
            if outcome == "lost":
                raise ValueError(message)
            if outcome == "send_restart":
                raise orca.RuntimeChanged()
            return {}, runtime_id
        assert args[1] == "inbox"
        return {"messages": [{"thread_id": client, "id": "msg_1", "run_id": "run_a",
                              "type": "handoff", "subject": "dkitchen", "body": message,
                              "to_handle": "term_worker", "read": 0}]}, runtime_id

    monkeypatch.setattr(orca_worker, "verify", verify)
    monkeypatch.setattr(orca_bridge, "_receive", bounded_receive)
    monkeypatch.setattr(orca, "_metadata", metadata)
    monkeypatch.setattr(orca_mail, "sleep", pause)
    with ThreadPoolExecutor(max_workers=1) as pool:
        if outcome in ("delivered", "long_turn", "probe_recovered", "preflight_recovered"):
            assert orca_mail.send_wake(binding, message, client) == {"request_id": client, "message_id": "msg_1"}
        else:
            with pytest.raises(orca.ExecutorError) as error:
                orca_mail.send_wake(binding, message, client)
            if outcome in ("probe_restart", "preflight_restart", "admission_restart"):
                assert isinstance(error.value, orca_mail.WakeUnverified)
                assert error.value.reason == "runtime_changed"
                assert error.value.refused == (outcome == "probe_restart")
            elif outcome.endswith("exhausted"):
                assert isinstance(error.value, orca_mail.WakeUnverified)
                assert error.value.refused == (outcome == "probe_exhausted")
            elif preflight:
                assert isinstance(error.value, orca.HandoffNotSent)
            elif outcome in ("lost", "send_restart"):
                assert type(error.value) is orca.ExecutorError and error.value.request_id == client
            else:
                assert isinstance(error.value, orca.HandoffRefused)
                assert error.value.code == ("recipient_busy" if outcome == "revoked" else "recipient_unreachable")
        assert len(children) == 1
        children[0].result(timeout=1)
    if checks and outcome.endswith("_restart"):
        assert len(checks) == 2
        assert len(sent) == int(outcome == "probe_restart")
        assert sleeps == ([2, 1] if sent else [1])
    elif checks:
        assert len(checks) == 4
        assert len(sent) == {"probe_exhausted": 1, "preflight_exhausted": 0}.get(outcome, 2)
        if checks[0] == "probe":
            assert sleeps == [2, 1, 2, 4]
        else:
            assert sleeps == [1, 2, 4] + ([2] if sent else [])
    elif outcome == "long_turn":
        assert sum(sleeps) > 600 and len(sent) == 26
    else:
        assert len(sleeps) == (0 if preflight else 1)
        assert len(sent) == (0 if preflight else 1 if outcome == "revoked" else 2)
    with pytest.raises(FileExistsError):
        orca_bridge._run(str(root / client))
    for path in ("permit.json", "receipt.json"):
        assert message not in (root / client / path).read_text()


@pytest.mark.parametrize("fault", ["create", "restart", "ready", "identity", "permit", "receipt", "mixed"])
def test_only_a_fresh_wake_before_the_permit_write_can_prove_no_send(bridge, monkeypatch, fault):
    from dkitchen import ding, orca_mail

    binding, root, terminal = bridge
    client = str(uuid4())
    directory = root / client
    save = ding.save_dispatch

    def create(*args, runtime_id, **kw):
        assert args[:2] == ("terminal", "create")
        if fault == "create":
            raise ValueError("lost create reply")
        if fault == "restart":
            raise orca.RuntimeChanged()
        return {"terminal": terminal}, runtime_id

    def receive(path, seconds, *, follow_busy=False):
        if path.name == "ready.json" and fault != "ready":
            return {"handle": terminal["handle"], "cwd": "/" if fault == "identity" else binding["cwd"]}
        if fault == "mixed":
            return {"runtime_changed": "not_sent", "result": None}
        raise orca.ExecutorError("timeout")

    def write(path, data):
        save(path, data)
        if fault == "permit":
            raise OSError("unconfirmed permit write")

    monkeypatch.setattr(orca, "_metadata", create)
    monkeypatch.setattr(orca_bridge, "_receive", receive)
    monkeypatch.setattr(ding, "save_dispatch", write)
    with pytest.raises(orca.ExecutorError) as error:
        orca_bridge.send(binding, "private wake", client, wake=True)
    issued = fault in {"permit", "receipt", "mixed"}
    if fault == "restart":
        assert isinstance(error.value, orca_mail.WakeUnverified)
        assert error.value.reason == "runtime_changed" and not error.value.refused
    else:
        assert type(error.value) is (orca.ExecutorError if issued else orca.HandoffNotSent)
    assert (directory / "permit.json").exists() == issued
    save(directory / "receipt.json", {"not_sent": True})
    with pytest.raises(orca.ExecutorError, match="already") as replay:
        orca_bridge.send(binding, "private wake", client, wake=True)
    assert type(replay.value) is orca.ExecutorError


@pytest.mark.parametrize("stalled", [False, True])
def test_only_fresh_busy_progress_extends_the_wait(tmp_path, monkeypatch, stalled):
    from types import SimpleNamespace

    path = tmp_path / "receipt.json"
    elapsed = 0

    def tick(seconds):
        nonlocal elapsed
        elapsed += 30
        assert elapsed <= 660
        if not stalled:
            data = {"busy": elapsed // 30 + 1} if elapsed < 630 else {"result": {"message_id": "msg_a"}}
            path.write_text(json.dumps(data))

    path.write_text(json.dumps({"busy": 1}))
    monkeypatch.setattr(orca_bridge, "time", SimpleNamespace(monotonic=lambda: elapsed, sleep=tick))
    if stalled:
        with pytest.raises(orca.ExecutorError, match="timed out"):
            orca_bridge._receive(path, 60, follow_busy=True)
        assert elapsed == 60
    else:
        assert orca_bridge._receive(path, 60, follow_busy=True) == {"result": {"message_id": "msg_a"}}
        assert elapsed > 600


def test_sender_exit_revokes_a_wake_even_if_the_permit_file_survives(tmp_path):
    from dkitchen import ding

    permit = {"wake": True}
    ding.save_dispatch(tmp_path / "permit.json", permit)
    with ding.writer(tmp_path / "sender.lock"):
        assert orca_bridge._wake_permitted(tmp_path, permit)
    assert not orca_bridge._wake_permitted(tmp_path, permit)


def test_late_bridge_refusal_cannot_prove_a_handoff_failed(tmp_path, monkeypatch):
    from types import SimpleNamespace

    path = tmp_path / "receipt.json"
    path.write_text(json.dumps({"refused": "recipient_busy"}))
    clock = iter([0, 0, 2])
    monkeypatch.setattr(orca_bridge, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    with pytest.raises(orca.ExecutorError, match="timed out"):
        orca_bridge._receive(path, 1)


def test_bridge_waits_across_timeouts_but_stops_on_a_different_run(monkeypatch):
    checks = iter([{"timedOut": True, "runId": "run_a", "messages": []},
                   {"runId": "run_b", "messages": []}])
    monkeypatch.setattr(orca, "_metadata", lambda *a, **kw: (next(checks), "runtime"))
    assert orca_bridge._wait("runtime", {"run_id": "run_a"}) == {"outcome": "unconfirmed"}
    assert list(checks) == []
