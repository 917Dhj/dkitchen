import json
import subprocess
from uuid import uuid4

import pytest

from dkitchen import ding, orca, orca_bridge, orca_mail, orca_worker


@pytest.fixture
def mail(monkeypatch, tmp_path):
    client = str(uuid4())
    binding = {
        "host": orca.local_host(), "runtime_id": "runtime", "run_id": "run_1", "dispatch_id": "ctx_1",
        "session_id": "structworker_1", "chat_id": "chat_1", "cwd": str(tmp_path),
        "pending": False, "released": False, "thread_id": str(uuid4()),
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


@pytest.mark.parametrize("sender", ["outside", "hint", "self_chat", "self_terminal"])
def test_senderless_and_self_wakes_use_a_separate_terminal(mail, monkeypatch, sender):
    binding, message, client, _rows, calls = mail
    monkeypatch.delenv("ORCA_AGENT_SESSION_ID")
    if sender == "hint":
        monkeypatch.setenv("ORCA_STRUCTURED_SESSION", "1")
    if sender == "self_chat":
        monkeypatch.setenv("ORCA_AGENT_SESSION_ID", binding["chat_id"])
    elif sender == "self_terminal":
        binding.update(session_id="term_1", chat_id=None)
        monkeypatch.setenv("ORCA_TERMINAL_HANDLE", binding["session_id"])
    receipt = {"request_id": client, "message_id": "msg_1"}

    def bridge(*args, wake):
        assert not wake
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
    ("runtime", 0, "recipient_busy", False),
    ("runtime", False, "unknown", False),
])
def test_only_explicit_refusal_by_the_original_runtime_proves_no_handoff(monkeypatch, runtime, applied, code, confirmed):
    def reject(argv, **kw):
        failure = {"ok": False, "_meta": {"runtimeId": runtime},
                   "error": {"code": code, "data": {"effectsApplied": applied, "hold": "busy"}}}
        raise subprocess.CalledProcessError(1, argv, output=json.dumps(failure).encode())

    monkeypatch.setattr(subprocess, "run", reject)
    with pytest.raises(ValueError) as error:
        orca._metadata("orchestration", "send", runtime_id="runtime", input_text="private")
    assert isinstance(error.value, orca.HandoffRefused) == confirmed
    if confirmed:
        assert error.value.code == code
        assert error.value.transient == (code == "recipient_busy")
    assert "private" not in str(error.value)


@pytest.mark.parametrize("command", [("worktree", "show"), ("orchestration", "worker-show")])
@pytest.mark.parametrize("code, runtime, expected", [
    ("runtime_unavailable", None, orca.ProbeUnavailable),
    ("runtime_timeout", "runtime", orca.ProbeUnavailable),
    ("runtime_connection_failed", None, orca.ProbeUnavailable),
    ("runtime_disconnected", "runtime", orca.ProbeUnavailable),
    ("runtime_rpc_queue_overloaded", "runtime", orca.ProbeUnavailable),
    ("runtime_unavailable", "different", orca.RuntimeChanged),
    ("runtime_access_denied", "runtime", ValueError),
    ("runtime_unknown", None, ValueError),
    ("runtime_timeout", "", ValueError),
])
def test_only_known_temporary_identity_failures_allow_another_read(monkeypatch, command, code, runtime, expected):
    def unavailable(argv, **kw):
        failure = {"ok": False, "_meta": {"runtimeId": runtime}, "error": {"code": code, "message": "private"}}
        raise subprocess.CalledProcessError(1, argv, output=json.dumps(failure).encode())

    monkeypatch.setattr(subprocess, "run", unavailable)
    with pytest.raises(ValueError) as error:
        orca._metadata(*command, runtime_id="runtime")
    assert type(error.value) is expected
    assert "private" not in str(error.value)


@pytest.mark.parametrize("command", [
    ("orchestration", "send"), ("orchestration", "worker-start"), ("orchestration", "inbox"),
    ("orchestration", "run-current"), ("terminal", "create"),
])
@pytest.mark.parametrize("runtime", [None, "different"])
def test_nonprobe_failures_never_authorize_retries(monkeypatch, command, runtime):
    def unavailable(argv, **kw):
        failure = {"ok": False, "_meta": {"runtimeId": runtime},
                   "error": {"code": "runtime_unavailable", "data": {"requestSent": False}}}
        raise subprocess.CalledProcessError(1, argv, output=json.dumps(failure).encode())

    monkeypatch.setattr(subprocess, "run", unavailable)
    with pytest.raises(ValueError) as error:
        orca._metadata(*command, runtime_id="runtime")
    changed_before_permit = runtime and command[1] in ("run-current", "create")
    assert type(error.value) is (orca.RuntimeChanged if changed_before_permit else ValueError)


@pytest.fixture
def busy(mail, monkeypatch):
    binding, _, _, _, calls = mail
    metadata = orca._metadata
    attempts = []
    sleeps = []

    def send(*args, **kwargs):
        if args[1] == "send" and attempts:
            calls.append("refused")
            raise attempts.pop(0)
        return metadata(*args, **kwargs)

    def route(thread):
        assert thread == binding["thread_id"]
        calls.append("route")
        return binding.copy()

    monkeypatch.setattr(orca_mail, "sleep", sleeps.append)
    monkeypatch.setattr(orca, "_metadata", send)
    monkeypatch.setattr(ding, "executor_route", route)
    return attempts, sleeps


def test_job_wake_waits_for_a_busy_turn_and_reuses_the_same_immediate_handoff(mail, busy):
    binding, message, client, _, calls = mail
    attempts, sleeps = busy
    attempts.extend(orca.HandoffRefused("recipient_busy", hold="busy") for _ in range(25))
    assert orca_mail.send_wake(binding, message, client) == {"request_id": client, "message_id": "msg_1"}
    assert calls == ["worktree", "verify", *(["refused", "route"] * 25), "send", "inbox"]
    assert sum(sleeps) > 600 and max(sleeps) == 30


@pytest.mark.parametrize("wake,code,hold", [
    (False, "recipient_busy", "busy"), (True, "recipient_unreachable", "busy"),
    (True, "recipient_busy", "behind-prompt"), (True, "recipient_busy", "detached"),
    (True, "recipient_busy", None),
])
def test_nontransient_refusals_and_regular_messages_never_retry(mail, busy, wake, code, hold):
    binding, message, client, _, calls = mail
    attempts, sleeps = busy
    attempts.append(orca.HandoffRefused(code, hold=hold))
    with pytest.raises(orca.HandoffRefused) as error:
        (orca_mail.send_wake if wake else orca_mail.send)(binding, message, client)
    assert error.value.code == code and not sleeps
    assert calls == ["worktree", "verify", "refused"]


@pytest.mark.parametrize("stop", ["changed", "settled", "timeout", "unreadable"])
def test_busy_wake_keeps_only_the_last_provable_outcome(mail, busy, monkeypatch, stop):
    binding, message, client, rows, calls = mail
    attempts, sleeps = busy
    attempts.append(orca.HandoffRefused("recipient_busy", hold="busy"))
    if stop == "changed":
        monkeypatch.setattr(ding, "executor_route", lambda thread: dict(binding, dispatch_id="new"))
    elif stop == "settled":
        def settled(thread):
            raise orca.ExecutorError("settled")
        monkeypatch.setattr(ding, "executor_route", settled)
    elif stop == "timeout":
        attempts.append(ValueError(message))
    else:
        rows.clear()
    with pytest.raises(orca.ExecutorError) as error:
        orca_mail.send_wake(binding, message, client)
    assert message not in str(error.value)
    if stop in ("timeout", "unreadable"):
        assert type(error.value) is orca.ExecutorError and error.value.request_id == client
        assert len(sleeps) == 1
    else:
        assert isinstance(error.value, orca.HandoffRefused) and error.value.code == "recipient_busy"
        assert "send" not in calls and calls.count("refused") == 1


@pytest.mark.parametrize("sender", ["self_chat", "self_terminal"])
def test_foreground_job_cannot_wait_for_its_own_turn_to_end(mail, monkeypatch, sender):
    binding, message, client, _, _ = mail
    if sender == "self_chat":
        monkeypatch.setenv("ORCA_AGENT_SESSION_ID", binding["chat_id"])
    else:
        monkeypatch.setenv("ORCA_TERMINAL_HANDLE", binding["session_id"])

    def refuse(*args, wake):
        assert not wake
        raise orca.HandoffRefused("recipient_busy", hold="busy")

    monkeypatch.setattr(orca_bridge, "send", refuse)
    with pytest.raises(orca.HandoffRefused):
        orca_mail.send_wake(binding, message, client)


@pytest.mark.parametrize("failures", [1, 3, 4])
def test_busy_wake_retries_only_the_identity_probe(mail, busy, monkeypatch, failures):
    binding, message, client, _, calls = mail
    attempts, sleeps = busy
    attempts.append(orca.HandoffRefused("recipient_busy", hold="busy"))
    probes = []

    def route(thread):
        probes.append(thread)
        assert calls.count("refused") == 1 and "send" not in calls
        if len(probes) <= failures:
            raise TimeoutError("temporary read timeout")
        return binding.copy()

    monkeypatch.setattr(ding, "executor_route", route)
    if failures == 4:
        with pytest.raises(orca_mail.WakeUnverified) as error:
            orca_mail.send_wake(binding, message, client)
        assert error.value.refused and "send" not in calls
    else:
        assert orca_mail.send_wake(binding, message, client)["message_id"] == "msg_1"
        assert calls.count("send") == 1
    assert probes == [binding["thread_id"]] * min(4, failures + 1)
    assert sleeps == [2, 1, 2, 4][:len(probes)]


@pytest.mark.parametrize("stop", ["changed", "recovered", "denied", "revoked", "send_timeout", "reset"])
def test_busy_wake_rechecks_do_not_authorize_a_different_or_uncertain_send(mail, busy, monkeypatch, stop):
    binding, message, client, _, calls = mail
    attempts, _ = busy
    attempts.append(orca.HandoffRefused("recipient_busy", hold="busy"))
    if stop == "send_timeout":
        attempts.append(TimeoutError("send outcome unknown"))
    if stop == "reset":
        attempts.append(orca.HandoffRefused("recipient_busy", hold="busy"))
    probes = []

    def route(thread):
        probes.append(thread)
        if len(probes) == 1 or (stop == "reset" and len(probes) % 4):
            raise orca.ProbeUnavailable("transient")
        if stop == "denied":
            raise PermissionError(13, "access denied")
        if stop == "recovered":
            return dict(binding, dispatch_id="new", runtime_id="new-runtime")
        return dict(binding, dispatch_id="new") if stop == "changed" else binding.copy()

    monkeypatch.setattr(ding, "executor_route", route)
    if stop == "reset":
        assert orca_mail.send_wake(binding, message, client)["message_id"] == "msg_1"
        assert len(probes) == 8 and calls.count("send") == 1
        return
    with pytest.raises(orca.ExecutorError) as error:
        orca_mail.send_here(binding, message, client, wake=True,
                            permitted=lambda: not (stop == "revoked" and probes))
    if stop == "send_timeout":
        assert type(error.value) is orca.ExecutorError and error.value.request_id == client
    elif stop == "recovered":
        assert isinstance(error.value, orca_mail.WakeUnverified)
        assert error.value.reason == "runtime_changed" and error.value.refused
    else:
        assert isinstance(error.value, orca.HandoffRefused)
    assert len(probes) <= 2 and "send" not in calls
