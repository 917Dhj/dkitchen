from uuid import uuid4

import pytest

from dkitchen import orca, orca_bridge, orca_mail, orca_worker


@pytest.fixture
def mail(monkeypatch, tmp_path):
    client = str(uuid4())
    binding = {
        "host": orca.local_host(), "runtime_id": "runtime", "run_id": "run_1", "dispatch_id": "ctx_1",
        "session_id": "structworker_1", "chat_id": "chat_1", "cwd": str(tmp_path),
        "pending": False, "released": False,
    }
    message = "--secret 'with quotes'\n第二行"
    row = {"run_id": "run_1", "to_handle": "structworker_1", "id": "msg_1", "type": "handoff",
           "thread_id": client, "read": 0, "subject": "dkitchen", "body": message}
    rows = [row]
    calls = []

    def metadata(*command, runtime_id, input_text=None):
        assert runtime_id == "runtime"
        calls.append(command[1])
        if command[1] == "send":
            assert command == (
                "orchestration", "send", "--to", "dispatch:ctx_1", "--type", "handoff",
                "--delivery", "immediate", "--thread-id", client, "--subject", "dkitchen",
                "--body-file", "-", "--full",
            )
            assert input_text == message
            return {}, runtime_id
        assert command == ("orchestration", "inbox", "--run", "run_1", "--limit", "1000", "--full")
        assert input_text is None
        return {"messages": rows}, runtime_id

    def check_worktree(received):
        assert received == binding
        calls.append("worktree")
        return tmp_path

    monkeypatch.setenv("ORCA_AGENT_SESSION_ID", "another_chat")
    monkeypatch.delenv("ORCA_TERMINAL_HANDLE", raising=False)
    monkeypatch.setattr(orca, "_check_worktree", check_worktree)
    monkeypatch.setattr(orca_worker, "verify", lambda received, **kw: calls.append("verify"))
    monkeypatch.setattr(orca, "_metadata", metadata)
    monkeypatch.setattr(orca_bridge, "send", lambda *_: pytest.fail("unexpected bridge"))
    return binding, message, client, rows, calls


@pytest.mark.parametrize("sender", ["chat", "terminal"])
def test_handoff_wait_reads_only_the_exact_worker_inbox(mail, monkeypatch, sender):
    binding, message, client, rows, calls = mail
    if sender == "terminal":
        monkeypatch.delenv("ORCA_AGENT_SESSION_ID")
        monkeypatch.setenv("ORCA_TERMINAL_HANDLE", "term_other")
        rows[0]["to_handle"] = "dispatch:ctx_1"
    rows.append(dict(rows[0], thread_id=str(uuid4()), read=1))
    assert orca_mail.send(binding, message, client) == {"request_id": client, "message_id": "msg_1"}
    assert calls == ["worktree", "verify", "send", "inbox"]
    assert orca_mail.wait(binding, client)["state"] == "timed_out"
    rows[0]["read"] = 1
    assert orca_mail.wait(binding, client, message=message, message_id="msg_1") == {
        "request_id": client, "message_id": "msg_1", "state": "done", "outcome": "success",
    }
    assert calls[-2:] == ["inbox", "inbox"]


@pytest.mark.parametrize("sender", ["outside", "self_chat", "self_terminal"])
def test_senderless_and_self_wakes_use_a_separate_terminal(mail, monkeypatch, sender):
    binding, message, client, _rows, calls = mail
    monkeypatch.delenv("ORCA_AGENT_SESSION_ID")
    if sender == "self_chat":
        monkeypatch.setenv("ORCA_AGENT_SESSION_ID", binding["chat_id"])
    elif sender == "self_terminal":
        binding.update(session_id="term_1", chat_id=None)
        monkeypatch.setenv("ORCA_TERMINAL_HANDLE", binding["session_id"])
    receipt = {"request_id": client, "message_id": "msg_1"}

    def bridge(*args):
        assert args == (binding, message, client)
        calls.append("bridge")
        return receipt

    monkeypatch.setattr(orca_bridge, "send", bridge)
    assert orca_mail.send(binding, message, client) == receipt
    assert calls == ["worktree", "verify", "bridge"]
    with pytest.raises(orca.ExecutorError):
        orca_mail.send_here(binding, message, client)


@pytest.mark.parametrize("changed", [
    {"run_id": "run_other"}, {"type": "status"}, {"subject": "other"}, {"body": "changed"},
    {"to_handle": "dispatch:ctx_other"}, {"id": ""}, {"read": True}, {"read": 2}, {"read": "1"},
])
def test_wrong_handoff_is_never_proof(mail, changed):
    binding, message, client, rows, calls = mail
    rows[0].update(changed)
    with pytest.raises(orca.ExecutorError) as error:
        orca_mail.send(binding, message, client)
    assert error.value.request_id == client and message not in str(error.value)
    with pytest.raises(orca.ExecutorError):
        orca_mail.wait(binding, client, message=message)
    assert calls.count("send") == 1


@pytest.mark.parametrize("mode", ["absent", "duplicate", "changed_id"])
def test_wait_denies_missing_ambiguous_or_changed_receipts(mail, mode):
    binding, _message, client, rows, calls = mail
    rows[0]["read"] = 1
    if mode == "absent":
        rows.clear()
        assert orca_mail.wait(binding, client)["state"] == "timed_out"
    else:
        if mode == "duplicate":
            rows.append(dict(rows[0]))
        else:
            rows[0]["id"] = "msg_other"
        with pytest.raises(orca.ExecutorError):
            orca_mail.wait(binding, client, message_id="msg_1")
    assert calls == ["inbox"]


@pytest.mark.parametrize("sender", ["chat", "outside"])
def test_lost_handoff_does_not_retry_or_leak_the_message(mail, monkeypatch, sender):
    binding, message, client, _rows, calls = mail

    def failed(*args, **kwargs):
        calls.append("lost")
        raise ValueError(message)

    if sender == "outside":
        monkeypatch.delenv("ORCA_AGENT_SESSION_ID")
        monkeypatch.setattr(orca_bridge, "send", failed)
    else:
        monkeypatch.setattr(orca, "_metadata", failed)
    with pytest.raises(orca.ExecutorError) as error:
        orca_mail.send(binding, message, client)
    assert error.value.request_id == client and message not in str(error.value)
    assert calls == ["worktree", "verify", "lost"]


def test_settled_worker_refused_before_send(mail, monkeypatch):
    binding, message, client, _rows, calls = mail

    def settled(*args, **kwargs):
        raise orca.ExecutorError("settled")

    monkeypatch.setattr(orca_worker, "verify", settled)
    with pytest.raises(orca.ExecutorError, match="settled"):
        orca_mail.send(binding, message, client)
    assert calls == ["worktree"]


def test_wait_does_not_disclose_an_inbox_error(mail, monkeypatch):
    binding, message, client, _rows, _calls = mail

    def bad_inbox(*args, **kwargs):
        raise ValueError(message)

    monkeypatch.setattr(orca, "_metadata", bad_inbox)
    with pytest.raises(orca.ExecutorError) as error:
        orca_mail.wait(binding, client)
    assert error.value.request_id == client and message not in str(error.value)


@pytest.mark.parametrize("changed", [{"released": True}, {"pending": True}, {"host": "other"}, {"run_id": None}])
def test_invalid_address_refuses_before_any_orca_call(mail, changed):
    binding, message, client, _rows, calls = mail
    with pytest.raises(orca.ExecutorError):
        orca_mail.send({**binding, **changed}, message, client)
    assert not calls


@pytest.mark.parametrize("runtime, applied, code, confirmed", [
    ("runtime", False, "recipient_busy", True),
    ("runtime", False, "recipient_unreachable", True),
    ("elsewhere", False, "recipient_busy", False),
    ("runtime", True, "recipient_busy", False),
    ("runtime", False, "unknown", False),
])
def test_only_explicit_refusal_by_the_original_runtime_proves_no_handoff(monkeypatch, runtime, applied, code, confirmed):
    import json
    import subprocess

    def reject(argv, **kw):
        failure = {"ok": False, "_meta": {"runtimeId": runtime},
                   "error": {"code": code, "data": {"effectsApplied": applied}}}
        raise subprocess.CalledProcessError(1, argv, output=json.dumps(failure).encode())

    monkeypatch.setattr(subprocess, "run", reject)
    with pytest.raises(ValueError) as error:
        orca._metadata("orchestration", "send", runtime_id="runtime", input_text="private")
    assert isinstance(error.value, orca.HandoffRefused) == confirmed
    assert "private" not in str(error.value)
