import json
import shlex
from contextlib import contextmanager, nullcontext
from uuid import uuid4

import pytest
from orca_fixtures import fail_worker, settle_worker, worker_done

from dkitchen import copies, ding, inbox


def hand_back(f, outcome="done"):
    if outcome == "recovered":
        assert ding.main(["recover", "42", "--dispatch", "ctx_new"]) == 0
    if outcome == "failed":
        fail_worker(f)
        assert ding.main(["release", "42", "--failed"]) == 0
    else:
        settle_worker(f)
        f.messages.append(worker_done(f, successor=True))
        if outcome != "unreleased":
            assert ding.main(["release", "42"]) == 0


def native_session(monkeypatch, kind="codex", session=None):
    for key in ("ORCA_AGENT_SESSION_ID", "CODEX_THREAD_ID", "CLAUDE_CODE_SESSION_ID", "ANTIGRAVITY_CONVERSATION_ID"):
        monkeypatch.delenv(key, raising=False)
    session = session or str(uuid4())
    key = {"codex": "CODEX_THREAD_ID", "claude": "CLAUDE_CODE_SESSION_ID", "agy": "ANTIGRAVITY_CONVERSATION_ID"}[kind]
    monkeypatch.setenv(key, session)
    monkeypatch.setattr(copies, "linked_worktree", lambda cwd: None)
    return session


NEW = ["new", "--issue", "42", "--via", "native", "--message", "Continue"]


@pytest.mark.parametrize("recovered_worker, outcome", [
    ({"restart": False}, "done"),
    ({"restart": False}, "failed"),
    ({}, "recovered"),
    ({"main": True, "restart": False}, "done"),
], indirect=["recovered_worker"])
@pytest.mark.parametrize("kind", ["codex", "claude", "agy"])
def test_native_replacement_uses_the_generated_claim(recovered_worker, monkeypatch, kind, outcome, capsys):
    f = recovered_worker
    hand_back(f, outcome)
    original = (f.intent.read_bytes(), f.address.read_bytes())
    comments = len(f.comments)
    messages = []

    @contextmanager
    def server(path):
        def call(method, params):
            if method == "thread/start":
                return {"thread": {"id": session}}
            if method == "thread/name/set":
                return {}
            assert method == "turn/start"
            messages.append(params["input"][0]["text"])
            return {"turn": {"id": "turn", "status": "inProgress"}}

        yield call

    monkeypatch.setattr(ding, "app_server", server)
    session = str(uuid4())
    capsys.readouterr()
    args = [*NEW, "--replace", "--executor", kind, "--name", "Next", "--cwd", str(f.cwd), "--socket", "/fake"]
    if kind != "codex":
        args.append("--print")
    assert ding.main(args) == 0
    message = messages[0] if kind == "codex" else capsys.readouterr().out
    command = shlex.split(message.split("`")[1])
    assert command == ["ding", "claim", "example/project#42", "--replace"]
    native_session(monkeypatch, kind, session)
    assert ding.main(command[1:]) == 0
    assert (f.intent.read_bytes(), f.address.read_bytes()) == original
    assert len(f.comments) == comments + 1
    assert f"{kind.capitalize()} owner: {session}" in f.comments[-1]["body"]
    assert f"{kind.capitalize()} session: {session}" in f.comments[-1]["body"]
    target = session if kind == "codex" else inbox.target(session, kind)
    assert ding.issue_session(f.ticket, repo=f.repo) == target


@pytest.mark.parametrize("recovered_worker", [{"restart": False}], indirect=True)
@pytest.mark.parametrize("fault", [
    "unreleased", "pending", "mismatch", "bad_phase", "missing_dispatch_id", "no_intent",
    "no_address", "invalid_binding", "proof_unknown", "no_replace", "no_owner", "other_worker", "job_active",
])
def test_native_new_and_claim_both_reject_unsafe_handoff(recovered_worker, monkeypatch, fault):
    f = recovered_worker
    hand_back(f, fault)

    def edit(path, field, value=None):
        row = json.loads(path.read_bytes())
        if value is None:
            del row[field]
        else:
            row[field] = value
        path.write_text(json.dumps(row))

    if fault == "pending":
        edit(f.address, "pending", True)
    elif fault == "mismatch":
        edit(f.address, "dispatch_id", "ctx_bad")
    elif fault == "bad_phase":
        edit(f.intent, "phase", "claiming")
    elif fault == "missing_dispatch_id":
        edit(f.intent, "dispatch_id")
    elif fault == "invalid_binding":
        edit(f.address, "released", 1)
    elif fault == "no_intent":
        f.intent.unlink()
    elif fault == "no_address":
        f.address.unlink()
    elif fault == "proof_unknown":
        f.messages.pop()
    elif fault == "no_owner":
        f.comments.clear()
    elif fault == "other_worker":
        f.comments.append({"body": f"Orca executor: worker {uuid4()}"})
    flags = [] if fault == "no_replace" else ["--replace"]
    native_session(monkeypatch)
    comments = f.comments.copy()
    with ding.registered_run(f.thread, f.cwd / "live.jsonl") if fault == "job_active" else nullcontext():
        assert ding.main([*NEW, "--print", *flags]) == 1
        assert ding.main([*NEW, "--cwd", str(f.cwd), "--name", "Next", "--socket", "/fake", *flags]) == 1
        assert ding.main(["claim", "42", *flags]) == 1
    assert f.comments == comments


@pytest.mark.parametrize("recovered_worker", [{"restart": False}], indirect=True)
@pytest.mark.parametrize("caller", ["bootstrap", "wrong_bootstrap", "old_chat", "terminal_worker", "old_thread"])
def test_worker_cannot_use_native_replacement(recovered_worker, monkeypatch, caller):
    f = recovered_worker
    hand_back(f)
    native_session(monkeypatch)
    comments = f.comments.copy()
    args = ["claim", "42", "--replace"]
    if caller == "bootstrap":
        args += ["--orca-worker", f.thread]
    elif caller == "wrong_bootstrap":
        args += ["--orca-worker", str(uuid4())]
    elif caller == "old_chat":
        monkeypatch.setenv("ORCA_AGENT_SESSION_ID", "chat")
    elif caller == "terminal_worker":
        monkeypatch.setenv("ORCA_TERMINAL_HANDLE", "structworker_handle")
    else:
        monkeypatch.setenv("CODEX_THREAD_ID", f.thread)
    assert ding.main(args) == 1
    assert f.comments == comments


@pytest.mark.parametrize("recovered_worker", [{"restart": False}], indirect=True)
def test_claim_rechecks_the_worker_after_native_dispatch(recovered_worker, monkeypatch):
    f = recovered_worker
    hand_back(f)
    assert ding.main([*NEW, "--print", "--replace"]) == 0
    comments = f.comments.copy()
    f.messages.pop()
    native_session(monkeypatch)
    assert ding.main(["claim", "42", "--replace"]) == 1
    assert f.comments == comments


@pytest.mark.parametrize("recovered_worker", [{"restart": False}], indirect=True)
def test_later_native_handoff_keeps_routing_to_current_owner(recovered_worker, monkeypatch):
    f = recovered_worker
    hand_back(f)
    native_session(monkeypatch, "claude")
    assert ding.main(["claim", "42", "--replace"]) == 0
    session = native_session(monkeypatch)
    assert ding.main(["claim", "42", "--replace"]) == 0
    assert ding.issue_session(f.ticket, repo=f.repo) == session
