"""Worker handback survives scratch cleanup without guessing job outcomes."""

import json
import os
from pathlib import Path
from uuid import uuid4

import pytest
from orca_fixtures import fail_worker, settle_worker, worker_done

from dkitchen import ding, orca


@pytest.fixture
def worker(recovered_worker, monkeypatch):
    monkeypatch.setattr(ding, "task_exit_code", lambda *a, **kw: (7, None))
    return recovered_worker


pytestmark = pytest.mark.parametrize("recovered_worker", [{"restart": False}], indirect=True)


def job(f, name="scratch.jsonl"):
    record = f.cwd / name
    assert ding.main(["run", f.thread, "--record", str(record), "--message", "Exited", "--", "task"]) == 7
    return ding.registered_runs(strict=True)[-1]


def done(f):
    settle_worker(f)
    f.messages.append(worker_done(f, successor=True))


def lose(f, name="old.jsonl", *, thread=None):
    with ding.registered_run(thread or f.thread, f.cwd / name) as run_id:
        pass
    return run_id


def acknowledge(*jobs, reason="Results independently verified"):
    return ["release", "42", *(arg for run in jobs for arg in ("--lost-job", run)), "--reason", reason]


def test_cleanup_after_exit_keeps_evidence(worker, capsys):
    run = job(worker)
    record = Path(run["record"])
    record.unlink()
    done(worker)
    capsys.readouterr()
    assert ding.run_state(run, strict=True) == "exited(7)"
    assert ding.main(["release", "42"]) == 0
    out = capsys.readouterr().out
    assert run["run_id"] in out and "exit 7" in out
    assert ding.main(["close", "42", "--dry-run"]) == 0
    assert not record.exists()


def gone(pid, signal):
    raise ProcessLookupError


def test_lost_jobs_are_named_and_require_one_decision_for_each(worker, monkeypatch, capsys):
    a, b = lose(worker, "one"), lose(worker, "two")
    done(worker)
    capsys.readouterr()
    assert ding.main(["release", "42"]) == 1
    err = capsys.readouterr().err
    for run, name in ((a, "one"), (b, "two")):
        assert run in err and str(worker.cwd / name) in err
    before = worker.address.read_bytes()
    monkeypatch.setattr(os, "kill", gone)
    for args in (acknowledge(a), acknowledge(a, b, str(uuid4())), acknowledge(a, a, b),
                 acknowledge(a, b, reason=" "), acknowledge(), ["release", "42", "--lost-job", a]):
        assert ding.main(args) == 1
        assert worker.address.read_bytes() == before
    args = acknowledge(a, b)
    capsys.readouterr()
    assert ding.main(args) == 0
    out = capsys.readouterr().out
    assert out.count("exit unknown") == 2 and a in out and b in out and args[-1] in out
    saved = json.loads(worker.address.read_bytes())
    assert orca.valid_executor_fields(saved)
    assert {entry["run_id"] for entry in saved["lost_jobs"]} == {a, b}
    for entry in saved["lost_jobs"]:
        assert entry["reason"] == args[-1] and entry["timestamp_ns"] > 0
    assert ding.main(args) == ding.main(["release", "42"]) == 0
    assert ding.main(acknowledge(a, b, reason="changed")) == 1
    assert json.loads(worker.address.read_bytes()) == saved
    assert ding.main(["close", "42", "--dry-run"]) == 0


@pytest.mark.parametrize("failed", [False, True])
def test_both_copies_gone_through_native_takeover(worker, failed, monkeypatch, capsys):
    f = worker
    run = job(f)
    original = f.intent.read_bytes()
    receipt = ding.worker_job_record(run["run_id"])
    assert receipt.read_bytes() == Path(run["record"]).read_bytes()
    assert receipt.stat().st_mode & 0o077 == 0
    Path(run["record"]).unlink()
    receipt.unlink()
    monkeypatch.setattr(os, "kill", gone)
    args = acknowledge(run["run_id"])
    assert ding.main(args) == 1
    if failed:
        fail_worker(f)
        assert ding.main(args) == 1
        args.append("--failed")
    else:
        done(f)
        assert ding.main([*args, "--failed"]) == 1
    assert ding.main(["release", "42", *(["--failed"] if failed else [])]) == 1
    assert ding.main(args) == 0
    assert ding.main(["close", "42", "--dry-run"]) == 0
    released = f.address.read_bytes()
    assert ding.main(["new", "--via", "native", "--issue", "42", "--replace", "--print",
                      "--executor", "codex", "--message", "Follow up"]) == 0
    uid = str(uuid4())
    monkeypatch.delenv("ORCA_AGENT_SESSION_ID")
    monkeypatch.setenv("CODEX_THREAD_ID", uid)
    monkeypatch.setattr("dkitchen.copies.linked_worktree", lambda path: None)
    assert ding.main(["claim", "42", "--replace"]) == 0
    assert ding.issue_session(f.ticket, repo=f.repo) == uid
    assert f.intent.read_bytes() == original and f.address.read_bytes() == released


@pytest.mark.parametrize("case", ["lock", "pid", "foreign", "tmux", "unknown", "missing_lock",
                                  "complete", "malformed", "pending", "corrupt", "other_owner"])
def test_lost_job_ack_is_narrow(worker, monkeypatch, case):
    f = worker
    run_id = lose(f, thread=str(uuid4()) if case == "foreign" else f.thread)
    if case == "complete":
        run_id = job(f)["run_id"]
    done(f)
    before = f.address.read_bytes()
    if case == "pid":
        monkeypatch.setattr(os, "kill", lambda *args: None)
        monkeypatch.setattr(ding, "is_run_wrapper", lambda argv: True)
    else:
        monkeypatch.setattr(os, "kill", gone)
    lock = ding.run_registry().parent / "run-locks" / f"{run_id}.lock"
    if case == "tmux":
        f.panes = f"work\t0\tpython\t{f.cwd}\n"
    if case == "missing_lock":
        lock.unlink()
    if case == "unknown":
        ding.append_jsonl(f.cwd / "old.jsonl", {"event": "task_exit", "run_id": run_id, "exit_code": 0,
                                                "thread_id": f.thread, "orca_binding": json.loads(before)})
    if case == "malformed":
        (f.cwd / "old.jsonl").write_text("partial")
    if case == "pending":
        f.messages[0]["read"] = 0
        monkeypatch.setattr(ding, "outstanding_messages", lambda row: {"message"})
    if case == "corrupt":
        f.messages.pop()
    if case == "other_owner":
        f.comments.clear()
    if case == "lock":
        with ding.writer(lock):
            assert ding.main(acknowledge(run_id)) == 1
    else:
        assert ding.main(acknowledge(run_id)) == 1
    assert f.address.read_bytes() == before


@pytest.mark.parametrize("case", ["probe", "uncertain", "confirm", "confirm_after_cleanup", "corrupt", "partial", "conflict", "same_path"])
def test_job_copies_preserve_wake_semantics(worker, monkeypatch, capsys, case):
    from dkitchen import orca_mail

    f = worker

    def failure(*args, **kw):
        raise AttributeError("unavailable")

    with monkeypatch.context() as patch:
        if case == "probe":
            patch.setattr(orca_mail, "probe_wake", failure)
        if case in ("uncertain", "confirm", "confirm_after_cleanup"):
            patch.setattr(orca_mail, "wait", failure)
        run = job(f)
    record = Path(run["record"])
    saved = ding.worker_job_record(run["run_id"])
    events = list(map(json.loads, record.read_bytes().splitlines()))
    if case == "confirm_after_cleanup":
        record.unlink()
        assert ding.main(["delivery", events[0]["client_message_id"], "--record", str(record)]) == 0
        assert not record.exists()
    if case == "confirm":
        assert ding.main(["delivery", events[0]["client_message_id"], "--record", str(record)]) == 0
        assert saved.read_bytes() == record.read_bytes()
    if case == "partial":
        record.write_text(json.dumps(events[0]) + "\n")
    elif case == "conflict":
        events[0]["exit_code"] = 0
        record.write_text("".join(json.dumps(e) + "\n" for e in events))
    elif case != "confirm_after_cleanup":
        record.unlink()
    if case == "corrupt":
        saved.write_text("partial")
    if case == "same_path":
        job(f)
    done(f)
    blocked = case in ("uncertain", "conflict", "corrupt")
    capsys.readouterr()
    assert ding.main(["release", "42"]) == int(blocked)
    if blocked:
        assert ding.main(acknowledge(run["run_id"])) == 1
    else:
        assert "exit 7" in capsys.readouterr().out
    assert ding.main(["close", "42", "--dry-run"]) == int(blocked)


def test_cleanup_after_handback_can_add_an_ack_without_changing_the_first(worker, monkeypatch):
    f = worker
    monkeypatch.setattr(os, "kill", gone)
    first = lose(f)
    second = job(f)
    done(f)
    assert ding.main(acknowledge(first)) == 0
    original = json.loads(f.address.read_bytes())
    Path(second["record"]).unlink()
    ding.worker_job_record(second["run_id"]).unlink()
    assert ding.main(["close", "42", "--dry-run"]) == 1
    args = acknowledge(second["run_id"], reason="Later cleanup")
    f.panes = f"work\t0\tpython\t{f.cwd}\n"
    assert ding.main(args) == 1
    f.panes = ""
    evidence = f.messages.pop()
    assert ding.main(args) == 1
    f.messages.append(evidence)
    assert json.loads(f.address.read_bytes()) == original
    assert ding.main(args) == ding.main(args) == 0
    updated = json.loads(f.address.read_bytes())
    assert updated["lost_jobs"][:1] == original["lost_jobs"]
    assert updated["lost_jobs"][1]["run_id"] == second["run_id"]
    assert len(updated["lost_jobs"]) == 2
    assert ding.main(["close", "42", "--dry-run"]) == 0


@pytest.mark.parametrize("event", ["task_exit", "orca_request", "notification"])
def test_a_failed_scratch_append_keeps_private_evidence(worker, monkeypatch, event):
    append = ding.append_jsonl

    def broken(path, item):
        if path.parent == worker.cwd and item["event"] == event:
            raise OSError("scratch unavailable")
        append(path, item)

    monkeypatch.setattr(ding, "append_jsonl", broken)
    run = job(worker)
    done(worker)
    assert ding.run_state(run, strict=True) == "exited(7)"
    assert ding.main(["release", "42"]) == 0


@pytest.mark.parametrize("fault", ["link", "other_job", "wrong_thread", "partial"])
def test_unusable_private_receipt_cannot_be_waived(worker, monkeypatch, fault):
    f = worker
    run = job(f)
    record = Path(run["record"])
    saved = ding.worker_job_record(run["run_id"])
    if fault == "link":
        saved.unlink()
        saved.symlink_to(record)
    else:
        record.unlink()
        events = list(map(json.loads, saved.read_bytes().splitlines()))
        if fault == "partial":
            events = events[:1]
        else:
            events[0]["run_id" if fault == "other_job" else "thread_id"] = str(uuid4())
        saved.write_text("".join(json.dumps(e) + "\n" for e in events))
    monkeypatch.setattr(os, "kill", gone)
    done(f)
    assert ding.main(["release", "42"]) == 1
    assert ding.main(acknowledge(run["run_id"])) == 1
    assert ding.main(["close", "42", "--dry-run"]) == 1
