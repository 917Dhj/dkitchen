"""A native successor's job is acknowledged separately from the released Worker."""

import json
import os
import shlex
import subprocess
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import pytest
from orca_fixtures import fail_worker, settle_worker, worker_done

from dkitchen import agy, copies, ding, inbox, native_jobs, orca_mail

pytestmark = pytest.mark.parametrize("recovered_worker", [{"restart": False}], indirect=True)
CLOSE = ["close", "42", "--dry-run"]
NEW = ["new", "--via", "native", "--issue", "42", "--replace", "--print", "--message", "Continue"]
CLAIM = ["claim", "42", "--replace"]


def acknowledge(*ids, reason="Reviewed the result and exit log"):
    return ["release", "42", *(arg for run in ids for arg in ("--ack-job", run)), "--reason", reason]


def stopped(pid, signal):
    raise ProcessLookupError


@pytest.fixture
def predecessor(recovered_worker, monkeypatch):
    monkeypatch.setattr(os, "kill", stopped)
    monkeypatch.setattr(ding, "task_exit_code", lambda *a, **kw: (7, None))
    return recovered_worker


def hand_over(f, kind, monkeypatch, *, failed=False):
    with ding.registered_run(f.thread, f.cwd / "old.jsonl") as old:
        pass
    release = ["release", "42", "--lost-job", old, "--reason", "Verified the Worker job"]
    if failed:
        fail_worker(f)
        release.append("--failed")
    else:
        settle_worker(f)
        f.messages.append(worker_done(f, successor=True))
    assert ding.main(release) == 0
    original = f.intent.read_bytes(), f.address.read_bytes()
    uid = str(uuid4())
    monkeypatch.delenv("ORCA_AGENT_SESSION_ID")
    env = {"codex": "CODEX_THREAD_ID", "claude": "CLAUDE_CODE_SESSION_ID", "agy": "ANTIGRAVITY_CONVERSATION_ID"}
    monkeypatch.setenv(env[kind], uid)
    monkeypatch.setattr(copies, "linked_worktree", lambda cwd: None)
    monkeypatch.setattr(inbox, "active", lambda *args: False)
    monkeypatch.setattr(agy, "get_conversation", lambda *args: None)
    assert ding.main(CLAIM) == 0
    f.owner = uid if kind == "codex" else inbox.target(uid, kind)
    f.delivery, f.status = "unknown", "idle"

    @contextmanager
    def server(path, **kwargs):
        def call(method, params):
            assert method == "thread/list"
            return {"data": [{"id": uid, "cwd": str(f.cwd), "status": {"type": f.status}}]}
        yield call

    monkeypatch.setattr(ding, "app_server", server)
    monkeypatch.setattr(ding, "socket_candidates", lambda *args: ["/fixture"])
    monkeypatch.setattr(ding, "wake_socket", lambda *args: "/fixture")
    monkeypatch.setattr(ding, "deliver_message", lambda *args, **kw: {"outcome": f.wake})
    monkeypatch.setattr(ding, "native_delivery_state", lambda *args, **kw: {"state": f.delivery})
    return original


@pytest.fixture
def successor(predecessor, request, monkeypatch):
    f = predecessor
    original = hand_over(f, getattr(request, "param", "codex"), monkeypatch)
    yield f
    assert (f.intent.read_bytes(), f.address.read_bytes()) == original


@pytest.fixture
def mixed_successor(predecessor, monkeypatch):
    f = predecessor
    record = f.cwd / "worker.jsonl"
    assert ding.main(["run", f.thread, "--record", str(record), "--message", "Exited", "--", "job"]) == 7
    f.later_loss = ding.registered_runs()[-1]["run_id"]
    hand_over(f, "codex", monkeypatch)
    record.unlink()
    ding.worker_job_record(f.later_loss).unlink()
    return f


def run_job(f, wake="failed"):
    f.wake = wake
    record = f.cwd / f"{uuid4()}.jsonl"
    assert ding.main(["run", f.owner, "--record", str(record), "--message", "Check results", "--", "job"]) == 7
    exited, notification = map(json.loads, record.read_bytes().splitlines())
    assert notification["outcome"] == wake
    return exited["run_id"]


@pytest.mark.parametrize("successor, wake, state", [
    ("codex", "failed", "notify_failed"),
    ("codex", "unknown", "notify_unknown"),
    ("codex", "lost", "lost"),
    ("claude", "no_listener", "notify_failed"),
    ("agy", "no_listener", "notify_failed"),
], indirect=["successor"])
def test_acknowledgement_unblocks_close_and_next_takeover(successor, wake, state, monkeypatch, capsys):
    f = successor
    run = run_job(f, "started" if wake == "lost" else wake)
    record = ding.registered_runs()[-1]
    assert record["ticket"] == f"{f.repo}#42"
    if wake == "lost":
        Path(record["record"]).unlink()
        ding.worker_job_record(run).unlink()
    assert ding.run_state(record, strict=True) == state
    for name in ("ANTIGRAVITY_CONVERSATION_ID", "CLAUDE_CODE_SESSION_ID"):
        monkeypatch.delenv(name, raising=False)
    next_owner = str(uuid4())
    monkeypatch.setenv("CODEX_THREAD_ID", next_owner)
    for command in (CLOSE, NEW, CLAIM):
        capsys.readouterr()
        assert ding.main(command) == 1
        error = capsys.readouterr().err
        assert state in error and f"ding release 42 --ack-job {run} --reason" in error
    assert ding.main(["release", "42", "--lost-job", run, "--reason", "Checked"]) == 1
    args = acknowledge(run)
    if wake == "lost":
        f.delivery = "queued"
        assert ding.main(args) == 1
        f.delivery = "unknown"
    if wake == "no_listener":
        assert ding.main(args) == 1
        assert len(inbox.take(f.owner)) == 1
    capsys.readouterr()
    assert ding.main(args) == 0
    output = capsys.readouterr().out
    assert run in output and state in output and ("exit unknown" if wake == "lost" else "exit 7") in output
    assert ding.main(args) == 0
    assert ding.main(acknowledge(run, reason="Different decision")) == 1
    for command in (CLOSE, NEW, CLAIM):
        assert ding.main(command) == 0
    assert ding.issue_session(f.ticket, repo=f.repo) == next_owner


def test_all_unresolved_jobs_must_be_named(successor):
    first, second = run_job(successor), run_job(successor, "unknown")
    assert ding.main(acknowledge(first)) == 1
    assert ding.main(acknowledge(second)) == 1
    assert ding.main(CLOSE) == 1
    assert ding.main(acknowledge(first, second)) == 0
    assert ding.main(CLOSE) == 0


@pytest.mark.parametrize("successor", ["agy", "claude"], indirect=True)
def test_waiting_listener_must_read_queued_wake_before_close(successor, monkeypatch):
    f = successor
    with monkeypatch.context() as patch:
        patch.setattr(inbox, "listener", lambda *args: {"pid": 123})
        run = run_job(f, "inbox_queued")
    assert ding.main(CLOSE) == 1
    assert ding.main(acknowledge(run)) == 1
    assert len(inbox.take(f.owner)) == 1
    assert ding.main(CLOSE) == 0


def test_worker_and_native_jobs_can_be_acknowledged_together(mixed_successor):
    f = mixed_successor
    old, new = f.later_loss, run_job(f)
    intent, binding = f.intent.read_bytes(), json.loads(f.address.read_bytes())
    reason = "Verified both results"
    assert ding.main(["release", "42", "--lost-job", old, "--reason", reason]) == 1
    assert ding.main(acknowledge(new, reason=reason)) == 1
    assert json.loads(f.address.read_bytes()) == binding
    assert not native_jobs.decisions(f.repo, 42, f.thread)
    assert ding.main(CLOSE) == 1
    args = ["release", "42", "--lost-job", old, "--ack-job", new, "--reason", reason]
    assert ding.main(args) == ding.main(args) == 0
    assert ding.main(CLOSE) == 0
    updated = json.loads(f.address.read_bytes())
    addition = updated["lost_jobs"].pop()
    assert addition["run_id"] == old and addition["reason"] == reason
    assert updated == binding and f.intent.read_bytes() == intent
    decisions = native_jobs.decisions(f.repo, 42, f.thread)
    assert set(decisions) == {new} and decisions[new]["reason"] == reason


def test_prior_acknowledgement_does_not_cover_a_changed_exit(successor):
    run = run_job(successor)
    assert ding.main(acknowledge(run)) == 0
    assert ding.main(CLOSE) == 0
    for path in (Path(ding.registered_runs()[-1]["record"]), ding.worker_job_record(run)):
        exited, notification = map(json.loads, path.read_bytes().splitlines())
        exited["exit_code"] = 1
        path.write_text(f"{json.dumps(exited)}\n{json.dumps(notification)}\n")
    assert ding.main(CLOSE) == 1
    assert ding.main(acknowledge(run)) == 1


@pytest.mark.parametrize("case", ["running", "pid", "tmux", "active", "queued", "in_progress", "missing_reason",
                                  "blank_reason", "already_delivered"])
def test_ack_cannot_waive_unsafe_or_unrelated_states(successor, case, monkeypatch):
    f = successor
    run = run_job(f, "started" if case == "already_delivered" else "unknown")
    args = acknowledge(run)
    if case == "running":
        lock = ding.run_registry().parent / "run-locks" / f"{run}.lock"
        with ding.writer(lock):
            assert ding.main(args) == 1
        assert ding.main(CLOSE) == 1
        return
    if case == "pid":
        monkeypatch.setattr(os, "kill", lambda *args: None)
        monkeypatch.setattr(ding, "is_run_wrapper", lambda argv: True)
    elif case == "tmux":
        f.panes = f"issue42-job\t0\tpython\t{f.cwd}\n"
    elif case == "active":
        f.status = "active"
    elif case in ("queued", "in_progress"):
        f.delivery = case
    elif case == "missing_reason":
        args = args[:-2]
    elif case == "blank_reason":
        args[-1] = " "
    assert ding.main(args) == 1
    f.panes, f.status, f.delivery = "", "idle", "unknown"
    assert ding.main(CLOSE) == (0 if case == "already_delivered" else 1)


def test_matching_a_registered_copy_alone_does_not_authorize_ack(successor):
    f = successor
    with ding.registered_run(str(uuid4()), f.cwd / "unrelated.jsonl") as run:
        pass
    assert ding.main(CLOSE) == 1
    assert ding.main(acknowledge(run)) == 1
    assert ding.main(CLOSE) == 1


def test_other_ticket_in_same_checkout_blocks_only_while_running(successor, monkeypatch):
    f = successor
    with monkeypatch.context() as patch:
        patch.setattr(ding, "gh_json", lambda argv: {"body": "", "state": "open"})
        patch.setattr(ding, "gh_records", lambda resource: [])
        patch.setattr(ding, "post_owner", lambda *args: "fixture")
        assert ding.main(["claim", "43"]) == 0

    def check_while_running(*args, **kwargs):
        assert ding.registered_runs()[-1]["ticket"] == f"{f.repo}#43"
        assert ding.main(CLOSE) == 1
        return 7, None

    monkeypatch.setattr(ding, "task_exit_code", check_while_running)
    other_run = run_job(f)
    assert ding.main(acknowledge(other_run)) == 1
    assert ding.main(CLOSE) == 0


def test_ack_cannot_clear_a_workers_uncertain_notification(recovered_worker, monkeypatch):
    f = recovered_worker
    monkeypatch.setattr(os, "kill", stopped)
    monkeypatch.setattr(ding, "task_exit_code", lambda *a, **kw: (0, None))
    monkeypatch.setattr(orca_mail, "wait", lambda *a, **kw: {"state": "timed_out"})
    assert ding.main(["run", f.thread, "--record", str(f.cwd / "job"), "--message", "Done", "--", "job"]) == 0
    run = ding.registered_runs()[-1]
    assert ding.run_state(run, strict=True) == "notify_unknown"
    settle_worker(f)
    f.messages.append(worker_done(f, successor=True))
    assert ding.main(acknowledge(run["run_id"])) == 1
    assert ding.main(["release", "42"]) == 1
    assert ding.main(CLOSE) == 1


def test_failed_handback_stays_failed(predecessor, monkeypatch):
    f = predecessor
    original = hand_over(f, "codex", monkeypatch, failed=True)
    assert ding.main(acknowledge(run_job(f))) == 0
    assert ding.main(CLOSE) == 0
    assert (f.intent.read_bytes(), f.address.read_bytes()) == original


def test_confirmed_delivery_clears_successor_without_an_exception(successor, monkeypatch):
    f = successor
    run_job(f, "queued")
    job = ding.registered_runs()[-1]
    Path(job["record"]).unlink()
    assert ding.main(CLOSE) == 1
    monkeypatch.setattr(ding, "native_delivery_state", lambda *a, **kw: {"state": "completed", "turn_id": "t"})
    assert ding.main(["delivery", job["client_message_id"], "--record", job["record"]]) == 0
    assert not Path(job["record"]).exists()
    assert ding.main(CLOSE) == 0
    assert ding.main(NEW) == 0
    assert not native_jobs.decisions(f.repo, 42, f.thread)


@pytest.mark.parametrize("change", [False, True])
def test_tmux_wrapper_cannot_retarget_an_existing_launch(successor, monkeypatch, change):
    f = successor
    calls = []
    with monkeypatch.context() as patch:
        patch.setattr(ding.shutil, "which", lambda name: "/fake/tmux")
        patch.setattr(ding, "codex_launch_socket", lambda *a: "/fixture")
        patch.setattr(ding, "prune_launch_logs", lambda *a: None)
        original = subprocess.run

        def capture(argv, **kw):
            if argv[0] != "/fake/tmux":
                return original(argv, **kw)
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0)

        patch.setattr(subprocess, "run", capture)
        assert ding.main(["launch", "example", "--", "job"]) == 0
    inner = shlex.split(calls[-1][-1].split(" && exec ", 1)[1])
    if change:
        native_jobs.note_claim(f.owner, f.repo, 43)
        monkeypatch.setattr(ding, "task_exit_code", lambda *a, **kw: pytest.fail("claim changed"))
        assert ding.main(inner[2:]) == 1
        assert f.owner not in ding.latest_runs()
    else:
        f.wake = "failed"
        assert ding.main(inner[2:]) == 7
        job = ding.latest_runs()[f.owner]
        assert job["ticket"] == f"{f.repo}#42"
        assert ding.main(acknowledge(job["run_id"])) == 0


def test_explicit_issue_takes_precedence_over_most_recent_claim(successor):
    f = successor
    native_jobs.note_claim(f.owner, f.repo, 43)
    f.wake = "failed"
    assert ding.main(["run", f"{f.repo}#42", "--record", str(f.cwd / "out"),
                      "--message", "wake", "--", "job"]) == 7
    job = ding.latest_runs()[f.owner]
    assert job["ticket"] == f"{f.repo}#42"
    assert ding.main(acknowledge(job["run_id"])) == 0


@pytest.mark.parametrize("scope", ["exclusive", "ambiguous", "unregistered"])
def test_legacy_job_needs_an_exclusive_registered_copy(successor, monkeypatch, scope):
    f = successor
    with ding.registered_run(f.owner, f.cwd / "legacy") as run:
        pass
    entries = [{"path": str(f.cwd), "ticket": f"{f.repo}#{n}", "kind": "worktree", "recorded_by": f.owner} for n in
               {"exclusive": [42], "ambiguous": [42, 43], "unregistered": []}[scope]]
    monkeypatch.setattr(copies, "entries", lambda: entries)
    assert ding.main(CLOSE) == 1
    f.delivery = "queued"
    assert ding.main(acknowledge(run)) == 1
    f.delivery = "unknown"
    assert ding.main(acknowledge(run)) == (0 if scope == "exclusive" else 1)
    assert ding.main(CLOSE) == (0 if scope == "exclusive" else 1)
