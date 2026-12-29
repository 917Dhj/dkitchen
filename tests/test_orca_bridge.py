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
import json, sys, time
from pathlib import Path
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
        env = {"PATH": str(tmp_path), "ORCA_TERMINAL_HANDLE": terminal["handle"], "PYTHONPATH": str(cwd)}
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

    def send_here(row, text, client_id):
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


def test_bridge_waits_across_timeouts_but_stops_on_a_different_run(monkeypatch):
    checks = iter([{"timedOut": True, "runId": "run_a", "messages": []},
                   {"runId": "run_b", "messages": []}])
    monkeypatch.setattr(orca, "_metadata", lambda *a, **kw: (next(checks), "runtime"))
    assert orca_bridge._wait("runtime", {"run_id": "run_a"}) == {"outcome": "unconfirmed"}
    assert list(checks) == []
