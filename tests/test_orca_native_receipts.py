"""A native job can prove that a late Codex wake completed without resending."""

import json
from contextlib import contextmanager
from uuid import uuid4

import pytest

from dkitchen import ding, inbox


@pytest.fixture
def launch(tmp_path, monkeypatch):
    monkeypatch.setattr(ding, "task_exit_code", lambda *args, **kwargs: (7, None))
    monkeypatch.setattr(ding, "wake_socket", lambda *args: "/mock")

    def run(outcome="queued", provider="codex"):
        owner = str(uuid4())
        if provider != "codex":
            owner = inbox.target(owner, provider)
            monkeypatch.setattr(inbox, "deliver", lambda *args, **kwargs: {"outcome": outcome})
        monkeypatch.setattr(ding, "deliver_message", lambda *args, **kwargs: {"outcome": outcome})
        record = tmp_path / "job.jsonl"
        assert ding.main(["run", owner, "--record", str(record), "--message", "wake", "--", "task"]) == 7
        registered = ding.latest_runs()[owner]
        client = json.loads(record.read_bytes().splitlines()[-1])["client_message_id"]
        return registered, record, client

    return run


def observe(monkeypatch, run, client, *, turn="completed", queued=False, content="wake"):
    @contextmanager
    def server(path):
        def call(method, params):
            assert params["threadId"] == run["thread_id"]
            text = [{"type": "text", "text": content}]
            if method == "thread/queue/list":
                return {"data": [{"id": "q", "clientUserMessageId": client, "input": text}] if queued else []}
            assert method == "thread/turns/list"
            item = {"type": "userMessage", "clientId": client, "content": text}
            return {"data": [{"id": "turn", "status": turn, "items": [item]}] if turn else []}

        yield call

    monkeypatch.setattr(ding, "app_server", server)


@pytest.mark.parametrize("provider", ["codex", "agy", "claude"])
@pytest.mark.parametrize("outcome, state", [("started", "exited(7)"), ("failed", "notify_failed"),
                                            ("unknown", "notify_unknown")])
def test_private_receipt_survives_cleanup(launch, provider, outcome, state):
    run, record, _ = launch(outcome, provider)
    saved = ding.worker_job_record(run["run_id"])
    assert saved.read_bytes() == record.read_bytes()
    assert saved.stat().st_mode & 0o077 == 0
    record.unlink()
    assert ding.run_state(run, strict=True) == state


@pytest.mark.parametrize("outcome", ["queued", "queued_behind_active", "accepted", "unknown"])
@pytest.mark.parametrize("scratch", ["kept", "deleted", "reused"])
def test_confirm_completed_turn_only_on_original_job(launch, monkeypatch, outcome, scratch):
    run, record, client = launch(outcome)
    if scratch != "kept":
        record.unlink()
    if scratch == "reused":
        other, _, _ = launch()
        unrelated = record.read_bytes()
    saved = ding.worker_job_record(run["run_id"])
    original = saved.read_bytes()
    observe(monkeypatch, run, client)
    assert ding.run_state(run, strict=True) == "notify_unknown"
    for _ in range(2):
        assert ding.check_delivery(client, record, "/mock") == {"state": "completed", "turn_id": "turn"}
        assert ding.run_state(run, strict=True) == "exited(7)"
    assert saved.read_bytes().startswith(original)
    assert len(saved.read_bytes().splitlines()) == 3
    if scratch == "kept":
        assert saved.read_bytes() == record.read_bytes()
    elif scratch == "deleted":
        assert not record.exists()
    else:
        assert record.read_bytes() == unrelated
        assert ding.run_state(other, strict=True) == "notify_unknown"


@pytest.mark.parametrize("turn,queued,expected", [
    ("inProgress", False, "in_progress"), ("failed", False, "failed"), ("interrupted", False, "interrupted"),
    (None, False, "unknown"), (None, True, "queued"), ("completed", True, "queued"),
])
def test_only_completed_unqueued_turn_counts(launch, monkeypatch, turn, queued, expected):
    run, record, client = launch()
    observe(monkeypatch, run, client, turn=turn, queued=queued)
    original = record.read_bytes()
    assert ding.check_delivery(client, record, "/mock")["state"] == expected
    assert record.read_bytes() == original
    assert ding.run_state(run, strict=True) == "notify_unknown"


@pytest.mark.parametrize("queued", [False, True])
def test_no_message_only_checks_the_queue(launch, monkeypatch, queued):
    run, _, client = launch()
    observe(monkeypatch, run, client, queued=queued)
    monkeypatch.setattr(ding, "started_message", lambda *args: pytest.fail("No task text to match"))
    state = ding.native_delivery_state(run["thread_id"], client, None, "/mock")
    assert state == {"state": "queued" if queued else "unknown"}
    assert ding.native_delivery_state(run["thread_id"], None, None, "/mock") == state
    assert ding.native_delivery_state(run["thread_id"], str(uuid4()), None, "/mock") == {"state": "unknown"}


@pytest.mark.parametrize("keep", [0, 1])
def test_incomplete_caller_copy_still_allows_a_repeat_check(launch, monkeypatch, keep):
    run, record, client = launch()
    record.write_bytes(record.read_bytes().splitlines(keepends=True)[keep])
    observe(monkeypatch, run, client)
    for _ in range(2):
        assert ding.check_delivery(client, record, "/mock")["state"] == "completed"
        assert ding.run_state(run, strict=True) == "exited(7)"
    assert len(ding.worker_job_record(run["run_id"]).read_bytes().splitlines()) == 3


def test_saved_receipt_must_match_the_registered_client(launch, monkeypatch):
    run, record, client = launch()
    saved = ding.worker_job_record(run["run_id"])
    record.unlink()
    other = str(uuid4())
    saved.write_bytes(saved.read_bytes().replace(client.encode(), other.encode()))
    observe(monkeypatch, run, other)
    with pytest.raises(ValueError):
        ding.check_delivery(other, record, "/mock")
    assert ding.run_state(run, strict=True) == "unknown"


def test_cannot_reconcile_during_a_job_write(launch, monkeypatch):
    run, record, client = launch()
    observe(monkeypatch, run, client)
    lock = ding.run_registry().parent / "run-locks" / f"{run['run_id']}.lock"
    with ding.writer(lock), pytest.raises(RuntimeError, match="writer"):
        ding.check_delivery(client, record, "/mock")
    assert ding.run_state(run, strict=True) == "notify_unknown"


def test_legacy_registered_native_job_can_reconcile(tmp_path, monkeypatch):
    owner, client = str(uuid4()), str(uuid4())
    record = tmp_path / "legacy.jsonl"
    with ding.registered_run(owner, record) as run_id:
        route = {"run_id": run_id, "thread_id": owner, "client_message_id": client}
        ding.append_jsonl(record, dict(route, event="task_exit", message="wake", exit_code=7))
        ding.append_jsonl(record, dict(route, event="notification", outcome="unknown"))
    run = ding.latest_runs()[owner]
    observe(monkeypatch, run, client)
    assert ding.main(["delivery", client, "--record", str(record), "--socket", "/mock"]) == 0
    assert ding.run_state(run, strict=True) == "exited(7)"


def test_delivery_cannot_change_a_job_replaced_during_lookup(launch, monkeypatch):
    run, record, client = launch()
    saved = ding.worker_job_record(run["run_id"])
    changed = record.read_bytes().replace(b'"exit_code": 7', b'"exit_code": 0')

    def completed(*args, **kwargs):
        record.write_bytes(changed)
        saved.write_bytes(changed)
        return {"state": "completed", "turn_id": "turn"}

    monkeypatch.setattr(ding, "native_delivery_state", completed)
    with pytest.raises(ValueError):
        ding.check_delivery(client, record, "/mock")
    assert saved.read_bytes() == record.read_bytes() == changed


@pytest.mark.parametrize("fault", ["wrong_content", "different_record", "conflict"])
def test_unmatched_receipt_cannot_resolve_a_job(launch, monkeypatch, fault):
    run, record, client = launch()
    saved = ding.worker_job_record(run["run_id"])
    original = saved.read_bytes()
    observe(monkeypatch, run, client, content="other" if fault == "wrong_content" else "wake")
    if fault == "different_record":
        record = record.with_name("other.jsonl")
        record.write_bytes(original)
    elif fault == "conflict":
        record.write_bytes(original.replace(b'"exit_code": 7', b'"exit_code": 1'))
    with pytest.raises(ValueError):
        ding.check_delivery(client, record, "/mock")
    assert saved.read_bytes() == original
    assert ding.run_state(run, strict=True) in ("unknown", "notify_unknown")
