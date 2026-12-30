"""Exercise shared Git checkouts with local Git and simulated Orca and ticket services."""
import json
import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace

import pytest

from dkitchen import copies, ding, orca, orca_worker


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    root = tmp_path.resolve() / "main checkout"
    root.mkdir()
    monkeypatch.chdir(root)
    subprocess.run(["git", "init", "-q"], check=True)
    (root / ".dkitchen.toml").write_text('repo = "example/project"\n')
    subprocess.run(["git", "add", ".dkitchen.toml"], check=True)
    subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.org", "-c", "commit.gpgsign=false",
                    "commit", "-qm", "base"], check=True)
    f = SimpleNamespace(root=root, repo="example/project", main=True, runtime="rt", pane="", launches=[],
                        owners={}, done=[], sync=None)
    f.new = lambda n: ding.main(["new", "--via", "orca", "--issue", str(n), "--cwd", str(root),
                                 "--name", f"run-{n}", "--message", f"brief-{n}"])

    def metadata(*command, **kwargs):
        if command[:2] == ("worktree", "show"):
            path = command[-1].removeprefix("path:")
            return {"worktree": {"id": f"repo::{path}", "path": path, "repoId": "repo", "hostId": "local",
                                 "instanceId": "checkout", "isMainWorktree": f.main, "isBare": False,
                                 "isArchived": False}}, f.runtime
        if command == ("status",):
            return {"target": {"kind": "local"}, "runtime": {"reachable": True, "runtimeId": "rt"},
                    "caller": {"live": True, "orcaSessionId": "orca_session_id:" + os.environ["ORCA_AGENT_SESSION_ID"]}}, "rt"
        assert command[:2] == ("orchestration", "inbox")
        return {"messages": f.done}, "rt"

    def start(row, spec):
        n = row["ticket"]
        f.launches.append(n)
        if f.sync is not None:
            f.sync.wait(timeout=5)
        return {"run_id": "run", "task_id": f"task{n}", "dispatch_id": f"dispatch{n}", "session_id": f"handle{n}",
                "chat_id": f"chat{n}", "mode": "structured", "process_id": f"process{n}", "request_id": f"request{n}"}

    def show(row, deadline, *, runtime_id):
        assert runtime_id == f.runtime
        done = any(m["from_handle"] == row["session_id"] for m in f.done)
        return {"dispatch": {"status": "completed" if done else "dispatched", "capabilityRevokedAt": None},
                "worker": {"stage": "settled", "state": "succeeded"} if done else {"stage": "input_accepted", "state": "ready"},
                "projection": {"dispatchId": row["dispatch_id"], "taskId": row["task_id"], "runId": "run",
                               "outcome": "succeeded", "stage": {"activity": "done"}, "evidence": {"liveStatus": "fresh"}},
                "observation": {"status": "live"}}, runtime_id

    def post(repo, n, body):
        assert repo == f.repo and n not in f.owners
        f.owners[n] = ding.owner_references(body)
        return "fixture"

    run = subprocess.run

    def local(argv, **kwargs):
        if argv[:2] == ["tmux", "list-panes"]:
            return subprocess.CompletedProcess(argv, 0, f.pane, "")
        assert argv[0] == "git", argv
        return run(argv, **kwargs)

    monkeypatch.setattr(subprocess, "run", local)
    monkeypatch.setattr(orca, "_metadata", metadata)
    monkeypatch.setattr(orca_worker, "start", start)
    monkeypatch.setattr(orca_worker, "_show", show)
    monkeypatch.setattr(ding, "ticket_owners", lambda repo, n: f.owners.get(n, []).copy())
    monkeypatch.setattr(ding, "ticket_state", lambda *args: "open")
    monkeypatch.setattr(ding, "post_owner", post)
    return f


def test_main_workers_on_one_run_claim_and_hand_back_independently(checkout, monkeypatch, capsys):
    f = checkout
    f.sync = Barrier(2)
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(f.new, [41, 42])) == [0, 0]
    f.sync = None
    assert f.new(41) == 1 and sorted(f.launches) == [41, 42]
    threads = {n: ding.dispatch_record(f.repo, n)["thread_id"] for n in (41, 42)}
    assert threads[41] != threads[42]
    for n in (41, 42):
        args = ["claim", f"{f.repo}#{n}", "--orca-worker", threads[n]]
        other = 42 if n == 41 else 41
        monkeypatch.setenv("ORCA_AGENT_SESSION_ID", f"chat{other}")
        assert ding.main(args) == 1 and n not in f.owners
        assert f"brief-{n}" not in capsys.readouterr().out
        monkeypatch.setenv("ORCA_AGENT_SESSION_ID", f"chat{n}")
        assert ding.main(args) == 0
        out = capsys.readouterr().out
        assert "shared" in out and f"brief-{n}" in out
        assert ding.calling_executor()["thread_id"] == threads[n]
    assert not copies.entries()
    assert orca.protects_copy(f.root) and orca.protects_copy(f.root.parent)
    assert f.new(43) == 0

    payload = {"taskId": "task41", "dispatchId": "dispatch41", "outcome": "succeeded"}
    f.done.append({"type": "worker_done", "run_id": "run", "from_handle": "handle41", "to_handle": "run:run",
                   "id": "reply41", "body": "finished", "payload": json.dumps(payload)})
    assert ding.main(["release", "42"]) == 1
    with ding.registered_run(threads[42], f.root / "log42"):
        f.pane = f"issue41\t0\tpython\t{f.root}\n"
        assert ding.main(["release", "41"]) == 1
        scratch = f.root / "scratch41"
        scratch.mkdir()
        copies.record(f"{f.repo}#41", scratch, "dir", threads[41])
        f.pane = f"unnamed\t0\tpython\t{scratch}\n"
        assert ding.main(["release", "41"]) == 1
        f.pane = f"issue42\t0\tpython\t{f.root}\n"
        assert ding.main(["release", "41"]) == 0
        assert ding.main(["close", "41", "--dry-run"]) == 0
        assert "keep all sessions" in capsys.readouterr().out
    assert orca.executor_address(threads[42])["dispatch_id"] == "dispatch42"
    assert (f.root / ".git").is_dir() and [e["path"] for e in copies.entries()] == [str(scratch)]


def test_shared_main_serializes_same_ticket_and_deduplicates_pending_children(checkout, monkeypatch):
    f = checkout
    created = []

    def create(repo, parent, title, body):
        created.append(title)
        return 40 + len(created)

    monkeypatch.setattr(ding, "create_sub_issue", create)
    args = ["new", "--via", "orca", "--parent", "40", "--cwd", str(f.root), "--message", "run", "--name"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(ding.main, [args + ["first"], args + ["first"]])) == [0, 1]
        assert sorted(pool.map(f.new, [43, 43])) == [0, 1]
    assert ding.main([*args, "second"]) == 0
    assert created == ["first", "second"] and sorted(f.launches) == [41, 42, 43]


def test_runtime_restart_invalidates_old_worker_but_allows_new_ticket(checkout, monkeypatch):
    f = checkout
    assert f.new(41) == 0
    f.runtime = "new-runtime"
    monkeypatch.setenv("ORCA_AGENT_SESSION_ID", "chat41")
    assert ding.main(["claim", "41", "--orca-worker", ding.dispatch_record(f.repo, 41)["thread_id"]]) == 1
    assert not f.owners and f.new(42) == 0


def test_main_refuses_checkout_drift_and_unfinished_own_job(checkout, monkeypatch):
    f = checkout
    assert f.new(41) == 0
    row = ding.dispatch_record(f.repo, 41)
    thread = row["thread_id"]
    claim = ["claim", "41", "--orca-worker", thread]
    monkeypatch.setenv("ORCA_AGENT_SESSION_ID", "chat41")
    f.main = False
    assert ding.main(claim) == 1 and not f.owners
    f.main = True
    assert ding.main(claim) == 0
    with ding.registered_run(thread, f.root / "log"):
        chat, = ding.executor_checks(f.repo, 41, [thread])
        assert "ticket job running" in chat.blocker
    binding = orca.executor_address(thread)
    assert not ding.same_executor(row, dict(binding, shared_main=1))
    f.main = False
    assert orca.executor_status(f.repo, 41, thread).state == "unknown"


@pytest.mark.parametrize("main", [False, None, 1])
def test_git_and_orca_must_agree_before_opening_child(checkout, main, monkeypatch):
    f = checkout
    f.main = main
    monkeypatch.setattr(ding, "create_sub_issue", lambda *args: pytest.fail("created child"))
    assert ding.main(["new", "--via", "orca", "--parent", "40", "--cwd", str(f.root),
                      "--name", "probe", "--message", "run"]) == 1
    assert not f.launches


def test_nested_linked_tree_keeps_its_own_reservation(checkout):
    f = checkout
    nested = f.root / ".claude" / "worktrees" / "one"
    subprocess.run(["git", "worktree", "add", "-q", "--detach", str(nested)], check=True)
    for invalid in (nested.parent, f.root.parent, f.root / ".git"):
        with pytest.raises(ValueError):
            ding.orca_checkout(invalid)
    assert f.new(41) == 0
    assert not orca.protects_copy(nested)
    with pytest.raises(ValueError):
        ding.orca_checkout(nested)
    f.main = False
    args = ["new", "--via", "orca", "--cwd", str(nested), "--name", "edit", "--message", "edit", "--issue"]
    assert ding.main([*args, "42"]) == 0
    assert orca.protects_copy(nested)
    assert ding.main([*args, "43"]) == 1
    f.main = True
    assert f.new(44) == 0
