import errno
import json
import subprocess
import time
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from dkitchen import copies, ding, orca


@pytest.fixture
def recovered_worker(tmp_path, monkeypatch, request):
    settings = getattr(request, "param", {})
    main = settings.get("main", False)
    tmp_path = tmp_path / "checkout"
    tmp_path.mkdir()
    f = SimpleNamespace(
        repo="example/project", ticket=42, cwd=tmp_path, runtime="epoch_old",
        calls=[], sends=[], messages=[], comments=[], issue={"state": "open", "body": ""}, panes="", intermediate={},
    )
    f.intent = ding.dispatch_path(f.repo, f.ticket)
    (tmp_path / ".dkitchen.toml").write_text(f'repo = "{f.repo}"\n', encoding="utf-8")
    tree_id = f"project::{tmp_path}"
    chat, handle, run = "chat", "structworker_handle", "run"
    process = f"structured:{chat}"
    f.worktree = {
        "id": tree_id, "repoId": "project", "path": str(tmp_path), "hostId": "local",
        "isMainWorktree": main, "isBare": False, "isArchived": False, "instanceId": "instance",
    }
    effects = [
        {"kind": "worktree", "id": tree_id, "action": "reused"},
        {"kind": "terminal", "id": handle, "action": "created", "role": "agent", "sessionId": chat,
         "surface": "background"},
        {"kind": "dispatch_input", "id": handle, "role": "agent", "state": "accepted"},
    ]
    launch = {"requested": {"agent": "codex"}, "effective": {"agent": "codex"}}
    start = {
        "state": "ready", "stage": "input_accepted", "turnStart": "observed", "keptOpen": True,
        "runId": run, "taskId": "task_old", "dispatchId": "ctx_old", "mode": {"mode": "structured"},
        "mutation": {"requestId": "request_old", "replayed": False}, "launch": launch, "effects": effects,
    }
    f.old = {
        "dispatch": {
            "id": "ctx_old", "runId": run, "taskId": "task_old", "task_id": "task_old", "contractVersion": 1,
            "assigneeHandle": handle, "processIncarnation": process, "status": "dispatched",
            "hostScope": {"kind": "local", "hostId": "local"},
            "dispatchedAt": "start", "capabilityRevokedAt": None, "completedAt": None,
            "followUpOf": None, "followedBy": None,
        },
        "worker": {
            "dispatchId": "ctx_old", "runtimeEpoch": f.runtime, "state": "ready", "stage": "input_accepted",
            "worktreeId": tree_id, "agentTerminalHandle": handle, "effects": effects,
            "startOptions": {
                "mode": {"mode": "structured"}, "agent": "codex", "launch": launch,
                "resolvedWorktreeId": tree_id, "worktree": f"path:{tmp_path}", "terminal": None,
            },
        },
        "projection": {
            "dispatchId": "ctx_old", "taskId": "task_old", "runId": run,
            "stage": {"activity": "working"}, "evidence": {"liveStatus": "fresh"},
            "resource": {"id": "resource", "state": "owned", "ownerDispatchId": "ctx_old",
                         "releaseState": "retained", "terminalState": "retained"},
        },
        "terminalResource": {
            "id": "resource", "ownershipState": "owned", "releaseState": "retained", "terminalHandle": handle,
            "endpointIncarnation": process, "endpointId": f.runtime, "worktreeId": tree_id,
            "originDispatchId": "ctx_old", "ownerDispatchId": "ctx_old", "priorOwnerDispatchIds": [],
            "releaseRequestedAt": None, "releaseCompletedAt": None, "releaseError": None,
        },
        "handedOnTo": None, "observation": {"status": "live", "exactWorker": True, "addressable": True},
    }
    f.new = deepcopy(f.old)

    def fake_run(argv, **kwargs):
        if argv == ["git", "rev-parse", "--show-toplevel"]:
            return subprocess.CompletedProcess(argv, 0, str(Path.cwd()) + "\n")
        if argv[:2] == ["tmux", "list-panes"]:
            return subprocess.CompletedProcess(argv, 0, f.panes, "")
        assert argv[0] == "orca" and argv[-3:] == ["--environment", "local", "--json"], argv
        command = argv[2] if argv[1] in {"orchestration", "worktree"} else argv[1]
        f.calls.append(command)
        if command == "worker-start":
            assert b"ding claim example/project#42 --orca-worker" in kwargs["input"]
            result = start
        elif command == "worker-show":
            assert "--full" in argv
            dispatch = argv[argv.index("--dispatch") + 1]
            result = {"ctx_old": f.old, "ctx_new": f.new, **f.intermediate}.get(dispatch)
        elif command == "show" and argv[1] == "worktree":
            assert f"path:{tmp_path}" in argv
            result = {"worktree": f.worktree}
        elif command == "status":
            result = {"target": {"kind": "local"},
                      "caller": {"live": True, "orcaSessionId": f"orca_session_id:{chat}"},
                      "runtime": {"runtimeId": f.runtime, "reachable": True}}
        elif command == "send":
            recipient = argv[argv.index("--to") + 1]
            assert argv[argv.index("--delivery") + 1] == "immediate"
            body = kwargs["input"].decode()
            f.sends.append(recipient)
            f.messages.append({
                "type": "handoff", "run_id": run, "to_handle": recipient, "subject": "dkitchen",
                "body": body, "id": f"msg_{len(f.sends)}", "read": settings.get("read", 1),
                "thread_id": argv[argv.index("--thread-id") + 1],
            })
            result = {}
        elif command == "inbox":
            assert argv[argv.index("--run") + 1] == run and "--full" in argv
            result = {"messages": f.messages}
        else:
            pytest.fail(f"unexpected Orca command {argv}")
        data = {"ok": result is not None, "result": result, "_meta": {"runtimeId": f.runtime}}
        return subprocess.CompletedProcess(argv, 0, json.dumps(data).encode())

    def issue_json(argv):
        assert argv == ["api", f"repos/{f.repo}/issues/{f.ticket}"]
        return f.issue

    def issue_comments(resource):
        assert resource == f"repos/{f.repo}/issues/{f.ticket}/comments?per_page=100"
        return f.comments.copy()

    def post_owner(repo, ticket, body):
        assert (repo, ticket) == (f.repo, f.ticket)
        f.comments.append({"body": body})
        return "fixture"

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(copies, "shared_main_checkout", lambda path: main)
    monkeypatch.setattr(ding, "gh_json", issue_json)
    monkeypatch.setattr(ding, "gh_records", issue_comments)
    monkeypatch.setattr(ding, "post_owner", post_owner)
    monkeypatch.setattr(ding, "app_server", lambda *args: pytest.fail("unexpected App Server call"))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ORCA_AGENT_SESSION_ID", "coordinator")
    assert ding.main(["new", "--via", "orca", "--executor", "codex", "--issue", "42",
                      "--cwd", str(tmp_path), "--name", "Probe", "--message", "Original assignment"]) == 0
    f.thread = json.loads(f.intent.read_bytes())["thread_id"]
    f.address = orca.executor_path(f.thread)
    monkeypatch.setenv("ORCA_AGENT_SESSION_ID", chat)
    assert ding.main(["claim", f"{f.repo}#42", "--orca-worker", f.thread]) == 0
    monkeypatch.setenv("ORCA_AGENT_SESSION_ID", "coordinator")

    assert ding.main(["send", f.thread, "--from", "Verifier", "Before restart"]) == 0
    if not settings.get("restart", True):
        f.new = f.old
        return f
    f.runtime = "epoch_new"
    f.old["dispatch"].update(status="failed", capabilityRevokedAt="then", completedAt="then", followedBy="ctx_new")
    f.old["worker"].update(state="failed", stage="settled")
    f.old["projection"].update(outcome="failed", stage={"activity": "unknown"},
                               evidence={"liveStatus": "unavailable"})
    f.old["projection"]["resource"].update(state="transferred", ownerDispatchId="ctx_new", terminalState=None)
    f.old["handedOnTo"] = "ctx_new"
    f.new["dispatch"].update(id="ctx_new", taskId="task_new", task_id="task_new", followUpOf="ctx_old")
    f.new["worker"].update(dispatchId="ctx_new", runtimeEpoch=f.runtime)
    f.new["worker"]["startOptions"].update(
        agent=None, launch={"requested": {"agent": None}, "effective": {"agent": "codex"}},
        terminal=handle, worktree=f"id:{tree_id}",
        mode={"mode": "terminal", "preferred": "structured", "reason": "reused_terminal"},
    )
    f.new["worker"]["effects"][1] = {"kind": "terminal", "id": handle, "action": "reused", "role": "agent"}
    f.new["projection"].update(dispatchId="ctx_new", taskId="task_new", provider={"id": "codex"})
    f.new["projection"]["resource"].update(ownerDispatchId="ctx_new")
    for shown in (f.old, f.new):
        shown["terminalResource"].update(endpointId=f.runtime, ownerDispatchId="ctx_new",
                                         priorOwnerDispatchIds=["ctx_old"], retainedReason="user_requested")
    return f


def settle_worker(f):
    f.new["dispatch"].update(status="completed", completedAt="now", capabilityRevokedAt="now")
    f.new["worker"].update(state="succeeded", stage="settled")
    f.new["projection"].update(outcome="succeeded", stage={"activity": "done"})


def worker_done(f, *, successor, outcome=None):
    dispatch = (f.new if successor else f.old)["dispatch"]
    return {"id": f"done_{dispatch['id']}", "type": "worker_done", "run_id": dispatch["runId"],
            "to_handle": f"run:{dispatch['runId']}", "from_handle": dispatch["assigneeHandle"],
            "payload": json.dumps({"dispatchId": dispatch["id"], "taskId": dispatch["taskId"],
                                   "outcome": outcome or ("succeeded" if successor else "failed")}),
            "body": "Verified result." if successor else "Paused before restart.", "read": 1}


@pytest.mark.parametrize("recovered_worker", [{"restart": False}], indirect=True)
@pytest.mark.parametrize("fault", ["worktree", "worker", "verify", "metadata_io", "binding_io", "deadline"])
def test_transient_worker_probe_preserves_unknown_status_and_can_be_rechecked(recovered_worker, monkeypatch, fault):
    f = recovered_worker
    original = f.address.read_bytes()
    run, read = subprocess.run, Path.read_bytes
    lookups = 0

    def unavailable(argv, **kwargs):
        nonlocal lookups
        if argv[1:3] == ["orchestration", "worker-show"]:
            lookups += 1
            if fault == "metadata_io":
                raise OSError(errno.EIO, "sensitive details")
            if fault == "worker" or (fault == "verify" and lookups == 2):
                raise subprocess.TimeoutExpired(argv, kwargs["timeout"], output="sensitive details")
        if fault == "worktree" and argv[1:3] == ["worktree", "show"]:
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"], output="sensitive details")
        return run(argv, **kwargs)

    def unreadable(path):
        if path == f.address:
            raise OSError(errno.EIO, "sensitive details")
        return read(path)

    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "run", unavailable)
        if fault == "binding_io":
            patch.setattr(Path, "read_bytes", unreadable)
        if fault == "deadline":
            patch.setattr(orca, "_EXECUTOR_TIMEOUT", 0)
        if fault != "verify":
            assert orca.executor_status(f.repo, f.ticket, f.thread).state == "unknown"
        with pytest.raises(orca.ProbeUnavailable) as exc:
            ding.executor_route(f.thread)
        assert "sensitive" not in str(exc.value)
    assert ding.executor_route(f.thread) == json.loads(original)
    assert f.address.read_bytes() == original and f.sends == ["dispatch:ctx_old"]


@pytest.mark.parametrize("recovered_worker", [{"restart": False}], indirect=True)
@pytest.mark.parametrize("change", ["reassigned", "conflicting", "denied"])
def test_wake_rechecks_local_claim_even_if_the_old_worker_is_still_live(recovered_worker, monkeypatch, change):
    from dkitchen import orca_mail

    f = recovered_worker
    binding = ding.executor_route(f.thread)
    other = orca.executor_path(str(uuid4()))
    read, verify = Path.read_bytes, orca.verify_executor
    delays = []

    def check(row):
        if not delays:
            raise orca.ProbeUnavailable("timed out")
        verify(row)

    def pause(delay):
        delays.append(delay)
        if change == "reassigned":
            f.intent.write_text(json.dumps(dict(json.loads(f.intent.read_bytes()), dispatch_id="ctx_other")))
        else:
            other.write_text(json.dumps(dict(binding, thread_id=other.stem, ticket=43)))

    def read_binding(path):
        if path == other and change == "denied":
            raise PermissionError(errno.EACCES, "access denied")
        if path == other and len(delays) == 1:
            raise OSError(errno.EIO, "temporary failure")
        return read(path)

    monkeypatch.setattr(Path, "read_bytes", read_binding)
    monkeypatch.setattr(orca, "verify_executor", check)
    monkeypatch.setattr(orca_mail, "sleep", pause)
    with pytest.raises(orca.HandoffNotSent) as exc:
        orca_mail.send_wake(binding, "wake", str(uuid4()))
    assert not isinstance(exc.value, orca_mail.WakeUnverified)
    assert delays == ([1, 2] if change == "conflicting" else [1])
    assert f.sends == ["dispatch:ctx_old"]


@pytest.mark.parametrize("recovered_worker", [{"restart": False}], indirect=True)
@pytest.mark.parametrize("fault", ["moved", "settled", "missing", "released", "malformed", "denied", "bad_output"])
def test_unverified_route_is_not_a_transient_probe_failure(recovered_worker, monkeypatch, fault):
    f = recovered_worker
    if fault == "moved":
        f.old["dispatch"]["id"] = "other"
    elif fault == "settled":
        settle_worker(f)
        f.messages.append(worker_done(f, successor=True))
    elif fault == "missing":
        f.address.unlink()
    elif fault == "released":
        f.address.write_text(json.dumps(dict(json.loads(f.address.read_bytes()), released=True)))
    elif fault == "malformed":
        f.address.write_text("{")
    elif fault == "denied":
        def denied(*args, **kwargs):
            raise PermissionError(errno.EACCES, "denied")
        monkeypatch.setattr(subprocess, "run", denied)
    elif fault == "bad_output":
        monkeypatch.setattr(subprocess, "run", lambda argv, **kw: subprocess.CompletedProcess(argv, 0, b"{"))
    with pytest.raises(orca.ExecutorError) as exc:
        ding.executor_route(f.thread)
    assert not isinstance(exc.value, orca.ProbeUnavailable)


def test_send_timeout_is_not_a_probe_failure(monkeypatch):
    def timeout(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
    monkeypatch.setattr(subprocess, "run", timeout)
    with pytest.raises(ValueError) as exc:
        orca._metadata("orchestration", "send", runtime_id="epoch_old", input_text="Wake")
    assert not isinstance(exc.value, orca.ProbeUnavailable)


def test_recover_previews_and_rebinds_the_same_live_executor(recovered_worker, capsys):
    f = recovered_worker
    original_address, original_intent = f.address.read_bytes(), f.intent.read_bytes()
    original_sent = ding.sent_log().read_bytes()
    original_copies = copies.entries()
    capsys.readouterr()
    with pytest.raises(ValueError):
        ding.executor_route(f.thread)
    assert ding.main(["recover", "42"]) == 0
    assert "ctx_new" in capsys.readouterr().out
    assert f.address.read_bytes() == original_address and f.intent.read_bytes() == original_intent
    assert ding.main(["recover", "42", "--dispatch", "ctx_other"]) == 1
    assert f.address.read_bytes() == original_address and f.intent.read_bytes() == original_intent

    assert ding.main(["recover", "42", "--dispatch", "ctx_new"]) == 0
    rebound = f.address.read_bytes()
    assert ding.main(["recover", "42", "--dispatch", "ctx_new"]) == 0
    assert f.address.read_bytes() == rebound and f.intent.read_bytes() == original_intent
    assert ding.sent_log().read_bytes() == original_sent and copies.entries() == original_copies
    assert len(f.comments) == 1 and f.calls.count("worker-start") == 1
    assert f.sends == ["dispatch:ctx_old"]

    route = ding.executor_route(f.thread, f"{f.repo}#42")
    assert (route["runtime_id"], route["task_id"], route["dispatch_id"]) == ("epoch_new", "task_new", "ctx_new")
    old = json.loads(original_address)
    for key in ("repo", "ticket", "thread_id", "worktree_id", "instance_id", "mode", "session_id", "chat_id",
                "process_id", "run_id"):
        assert route[key] == old[key]
    assert orca.executor_status(f.repo, f.ticket, f.thread).state == "working"
    assert ding.main(["release", "42"]) == 1
    assert ding.main(["send", f.thread, "--from", "Verifier", "After restart"]) == 0
    assert f.sends == ["dispatch:ctx_old", "dispatch:ctx_new"]
    old_request = f.messages[0]["thread_id"]
    capsys.readouterr()
    assert ding.main(["delivery", old_request]) == 0
    assert json.loads(capsys.readouterr().out)["message_id"] == f.messages[0]["id"]
    assert f.sends == ["dispatch:ctx_old", "dispatch:ctx_new"]


@pytest.mark.parametrize("recovered_worker", [{"main": False}, {"main": True}], indirect=True)
def test_recover_requires_successful_completion_to_release(recovered_worker, capsys):
    f = recovered_worker
    settle_worker(f)
    f.messages += [worker_done(f, successor=False), worker_done(f, successor=True)]
    assert ding.main(["close", "42", "--dry-run"]) == 1
    assert "ding recover 42" in capsys.readouterr().err
    assert ding.main(["recover", "42", "--dispatch", "ctx_new"]) == 0
    f.messages.pop()
    capsys.readouterr()
    assert ding.main(["release", "42"]) == 1
    assert ding.main(["read", f.thread]) == 1
    assert json.loads(f.address.read_bytes())["released"] is False

    f.messages.append(worker_done(f, successor=True))
    f.new["projection"]["stage"]["activity"] = "working"
    assert ding.main(["release", "42"]) == 1
    f.new["projection"]["stage"]["activity"] = "done"
    capsys.readouterr()
    assert ding.main(["read", f.thread]) == 0
    assert capsys.readouterr().out.strip() == "Verified result."
    assert ding.main(["close", "42", "--dry-run"]) == 1
    assert ding.main(["release", "42"]) == 0
    assert ding.main(["close", "42", "--dry-run"]) == 0
    assert "would close example/project#42" in capsys.readouterr().out
    assert json.loads(f.address.read_bytes())["released"] is True
    assert orca.protects_copy(f.cwd)
    assert f.sends == ["dispatch:ctx_old"] and len(f.comments) == 1


@pytest.mark.parametrize("published", [False, True])
def test_recover_retries_an_interrupted_confirmation(recovered_worker, monkeypatch, published):
    f = recovered_worker
    before, intent = f.address.read_bytes(), f.intent.read_bytes()
    save = ding.save_dispatch
    confirm = ["recover", "42", "--dispatch", "ctx_new"]

    def interrupted(path, binding):
        assert path == f.address
        if published:
            save(path, binding)
        raise OSError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(ding, "save_dispatch", interrupted)
        assert ding.main(confirm) == 1
    assert (f.address.read_bytes() != before) is published
    assert ding.main(confirm) == 0
    address = json.loads(f.address.read_bytes())
    assert address["dispatch_id"] == "ctx_new"
    assert address["previous_dispatches"] == [
        {"runtime_id": "epoch_old", "task_id": "task_old", "dispatch_id": "ctx_old"},
    ]
    assert f.intent.read_bytes() == intent and f.sends == ["dispatch:ctx_old"]


def test_recovered_worker_needs_original_claim_and_live_lineage(recovered_worker):
    f = recovered_worker
    assert ding.main(["recover", "42", "--dispatch", "ctx_new"]) == 0
    f.new["dispatch"]["followUpOf"] = "ctx_elsewhere"
    assert orca.executor_status(f.repo, f.ticket, f.thread).state == "unknown"
    f.new["dispatch"]["followUpOf"] = "ctx_old"
    original = json.loads(f.intent.read_bytes())
    ding.save_dispatch(f.intent, dict(original, task_id="another_task"))
    assert orca.executor_status(f.repo, f.ticket, f.thread).state == "unknown"
    assert ding.main(["send", f.thread, "--from", "Verifier", "Do not send"]) == 1
    assert f.sends == ["dispatch:ctx_old"]


@pytest.mark.parametrize("recovered_worker", [{"read": 0}], indirect=True)
def test_pending_handoff_uses_the_old_recipient_in_the_verified_run(recovered_worker, capsys):
    f = recovered_worker
    pending = f.messages[0]
    client_id = pending["thread_id"]
    settle_worker(f)
    f.messages.append(worker_done(f, successor=True))
    assert ding.main(["recover", "42", "--dispatch", "ctx_new"]) == 0
    assert ding.main(["release", "42"]) == 1
    pending.update(read=1, to_handle="dispatch:ctx_new")
    assert ding.main(["delivery", client_id]) == 1
    pending["to_handle"] = "dispatch:ctx_old"
    capsys.readouterr()
    assert ding.main(["delivery", client_id]) == 0
    assert json.loads(capsys.readouterr().out)["message_id"] == pending["id"]
    assert ding.main(["release", "42"]) == 0
    assert f.sends == ["dispatch:ctx_old"]


def test_recovery_rejects_unconfirmed_intermediate_owner(recovered_worker):
    f = recovered_worker
    for shown in (f.old, f.new):
        shown["terminalResource"]["priorOwnerDispatchIds"] = ["ctx_old", "ctx_intermediate"]
    before = f.address.read_bytes()
    assert ding.main(["recover", "42", "--dispatch", "ctx_new"]) == 1
    assert f.address.read_bytes() == before


def test_recovered_worker_can_repeat_its_claim_without_a_second_owner(recovered_worker, monkeypatch, capsys):
    f = recovered_worker
    intent = f.intent.read_bytes()
    assert ding.main(["recover", "42", "--dispatch", "ctx_new"]) == 0
    monkeypatch.setenv("ORCA_AGENT_SESSION_ID", "chat")
    capsys.readouterr()
    assert ding.main(["claim", f"{f.repo}#42", "--orca-worker", f.thread]) == 0
    assert "Original assignment" in capsys.readouterr().out
    assert len(f.comments) == 1 and f.intent.read_bytes() == intent


@pytest.mark.parametrize("field", ["pending", "released"])
def test_non_writeable_claim_stays_unchanged(recovered_worker, field):
    f = recovered_worker
    ding.save_dispatch(f.address, dict(json.loads(f.address.read_bytes()), **{field: True}))
    before = f.address.read_bytes()
    assert ding.main(["recover", "42", "--dispatch", "ctx_new"]) == 1
    assert f.address.read_bytes() == before


def test_confirm_rechecks_the_resource_and_preserves_the_claim(recovered_worker):
    f = recovered_worker
    assert ding.main(["recover", "42", "--dispatch", "ctx_new"]) == 0
    before = f.address.read_bytes()
    f.new["terminalResource"]["id"] = f.new["projection"]["resource"]["id"] = "new_resource"
    assert ding.main(["recover", "42", "--dispatch", "ctx_new"]) == 1
    assert orca.executor_status(f.repo, f.ticket, f.thread).state == "unknown"
    assert f.address.read_bytes() == before


@pytest.mark.parametrize(("record", "section", "field", "value"), [
    ("old", None, "handedOnTo", None),
    ("old", "dispatch", "status", "dispatched"),
    ("new", "dispatch", "followUpOf", "unrelated_dispatch"),
    ("new", "dispatch", "runId", "unrelated_run"),
    ("new", "dispatch", "assigneeHandle", "unrelated_handle"),
    ("new", "dispatch", "processIncarnation", "structured:another_chat"),
    ("new", "projection", "provider", {"id": "another_agent"}),
    ("new", "worker", "runtimeEpoch", "epoch_old"),
    ("new", "worker", "worktreeId", "unrelated_worktree"),
    ("new", "terminalResource", "id", "different_resource"),
    ("new", "terminalResource", "ownerDispatchId", "unrelated_dispatch"),
    ("new", "terminalResource", "priorOwnerDispatchIds", []),
    ("new", "terminalResource", "releaseState", "released"),
    ("new", "terminalResource", "releaseState", "releasing"),
    ("new", "terminalResource", "releaseRequestedAt", "now"),
    ("new", "projection", "resource", {"state": "transferred", "ownerDispatchId": "ctx_other"}),
    ("new", "observation", "exactWorker", False),
    ("worktree", None, "instanceId", "replaced"),
    ("issue", None, "state", "closed"),
    ("issue", None, "body", "Orca executor: worker 00000000-0000-4000-8000-000000000042"),
])
def test_recover_refuses_missing_or_conflicting_proof(recovered_worker, record, section, field, value):
    f = recovered_worker
    target = getattr(f, record)
    if section:
        target = target[section]
    target[field] = value
    before = (f.address.read_bytes(), f.intent.read_bytes(), ding.sent_log().read_bytes(), copies.entries())
    assert ding.main(["recover", "42"]) == 1
    assert ding.main(["recover", "42", "--dispatch", "ctx_new"]) == 1
    assert (f.address.read_bytes(), f.intent.read_bytes(), ding.sent_log().read_bytes(), copies.entries()) == before
    assert f.calls.count("worker-start") == 1 and f.sends == ["dispatch:ctx_old"] and len(f.comments) == 1


@pytest.mark.parametrize("recovered_worker", [{"restart": False}, {"restart": False, "main": True}], indirect=True)
def test_finished_before_restart_can_hand_back_without_rebinding(recovered_worker, capsys):
    f = recovered_worker
    settle_worker(f)
    f.messages.append(worker_done(f, successor=True))
    original, intent = json.loads(f.address.read_bytes()), f.intent.read_bytes()
    f.runtime = "epoch_new"
    capsys.readouterr()
    assert ding.main(["status", "--issue", "42"]) == 0
    assert json.loads(capsys.readouterr().out)["type"] == "done"
    assert ding.main(["read", f.thread]) == 0
    assert capsys.readouterr().out.strip() == "Verified result."
    assert ding.main(["close", "42", "--dry-run"]) == 1
    assert ding.main(["release", "42"]) == 0
    assert ding.main(["close", "42", "--dry-run"]) == 0
    assert json.loads(f.address.read_bytes()) == dict(original, released=True)
    assert f.intent.read_bytes() == intent and f.sends == ["dispatch:ctx_old"]
    f.messages.pop()
    assert ding.main(["close", "42", "--dry-run"]) == 1


@pytest.mark.parametrize("recovered_worker", [{"restart": False}], indirect=True)
@pytest.mark.parametrize("case", ["worker_epoch", "endpoint", "worktree", "other_task", "runtime_changed"])
def test_finished_before_restart_requires_original_identity_and_stable_lookup(recovered_worker, monkeypatch, case):
    f = recovered_worker
    settle_worker(f)
    f.messages.append(worker_done(f, successor=True))
    f.runtime = "epoch_new"
    if case == "worker_epoch":
        f.old["worker"]["runtimeEpoch"] = f.runtime
    elif case == "endpoint":
        f.old["terminalResource"]["endpointId"] = f.runtime
    elif case == "worktree":
        f.worktree["instanceId"] = "replacement"
    elif case == "other_task":
        f.messages[-1]["payload"] = f.messages[-1]["payload"].replace("task_old", "other_task")
    else:
        run = subprocess.run

        def restart_at_inbox(argv, **kwargs):
            if argv[:3] == ["orca", "orchestration", "inbox"]:
                f.runtime = "another_" + f.runtime
            return run(argv, **kwargs)

        monkeypatch.setattr(subprocess, "run", restart_at_inbox)
    before = f.address.read_bytes()
    assert orca.executor_status(f.repo, f.ticket, f.thread).state == "unknown"
    assert ding.main(["read", f.thread]) == 1
    assert ding.main(["release", "42"]) == 1
    assert f.address.read_bytes() == before


@pytest.mark.parametrize("recovered_worker", [{"restart": False}], indirect=True)
def test_restart_does_not_reactivate_an_open_dispatch(recovered_worker):
    f = recovered_worker
    f.runtime = "epoch_new"
    with pytest.raises(ValueError):
        ding.executor_route(f.thread)
    assert ding.main(["send", f.thread, "--from", "Verifier", "Do not send"]) == 1
    assert ding.main(["release", "42"]) == 1
    assert f.sends == ["dispatch:ctx_old"]


@pytest.mark.parametrize("recovered_worker", [{"restart": False, "read": 0}], indirect=True)
def test_finished_before_restart_can_check_pending_delivery(recovered_worker):
    f = recovered_worker
    settle_worker(f)
    f.messages.append(worker_done(f, successor=True))
    f.runtime = "epoch_new"
    assert ding.main(["release", "42"]) == 1
    message = f.messages[0]
    message["read"] = 1
    assert ding.main(["delivery", message["thread_id"]]) == 0
    assert ding.main(["release", "42"]) == 0
    assert f.sends == ["dispatch:ctx_old"]


def add_intermediate(f):
    middle = deepcopy(f.new)
    middle["dispatch"].update(id="ctx_mid", taskId="task_mid", task_id="task_mid",
                              status="completed", followedBy="ctx_new", completedAt="then")
    middle["worker"].update(dispatchId="ctx_mid", state="succeeded", stage="settled")
    middle["projection"].update(dispatchId="ctx_mid", taskId="task_mid", outcome="succeeded")
    middle["projection"]["resource"].update(state="transferred")
    middle["handedOnTo"] = "ctx_new"
    f.new["dispatch"]["followUpOf"] = "ctx_mid"
    for shown in (f.old, middle, f.new):
        shown["terminalResource"]["priorOwnerDispatchIds"] = ["ctx_old", "ctx_mid"]
    f.intermediate["ctx_mid"] = middle
    return middle


def test_recover_verifies_every_dispatch_and_only_confirms_the_tail(recovered_worker, capsys):
    f = recovered_worker
    add_intermediate(f)
    settle_worker(f)
    f.messages.append(worker_done(f, successor=True))
    before = f.address.read_bytes()
    assert ding.main(["recover", "42"]) == 0
    preview = capsys.readouterr().out
    assert "ctx_mid" in preview and "--dispatch ctx_new" in preview
    assert ding.main(["recover", "42", "--dispatch", "ctx_mid"]) == 1
    assert f.address.read_bytes() == before
    assert ding.main(["recover", "42", "--dispatch", "ctx_new"]) == 0
    address = json.loads(f.address.read_bytes())
    assert [r["dispatch_id"] for r in address["previous_dispatches"]] == ["ctx_old", "ctx_mid"]
    assert ding.main(["release", "42"]) == 0
    assert ding.main(["close", "42", "--dry-run"]) == 0
    assert f.sends == ["dispatch:ctx_old"]


def test_recover_after_success_in_the_same_runtime(recovered_worker):
    f = recovered_worker
    f.runtime = "epoch_old"
    f.new["worker"]["runtimeEpoch"] = f.runtime
    for shown in (f.old, f.new):
        shown["terminalResource"]["endpointId"] = f.runtime
    f.old["dispatch"]["status"] = "completed"
    f.old["worker"]["state"] = "succeeded"
    f.old["projection"]["outcome"] = "succeeded"
    assert ding.main(["recover", "42", "--dispatch", "ctx_new"]) == 0
    assert ding.executor_route(f.thread)["dispatch_id"] == "ctx_new"


@pytest.mark.parametrize("case", ["skip", "cycle", "task", "resource", "process", "outcome", "active", "run"])
def test_recover_refuses_conflicting_middle_dispatch(recovered_worker, case):
    f = recovered_worker
    middle = add_intermediate(f)
    if case == "skip":
        f.new["dispatch"]["followUpOf"] = "ctx_old"
    elif case == "cycle":
        middle["dispatch"]["followUpOf"] = "ctx_mid"
    elif case == "task":
        middle["dispatch"]["taskId"] = middle["projection"]["taskId"] = "task_new"
    elif case == "resource":
        middle["terminalResource"]["id"] = "different"
    elif case == "process":
        middle["dispatch"]["processIncarnation"] = "structured:other"
    elif case == "outcome":
        middle["projection"]["outcome"] = "failed"
    elif case == "active":
        middle["dispatch"]["status"] = "dispatched"
    else:
        middle["dispatch"]["runId"] = "another_run"
    before = f.address.read_bytes()
    assert ding.main(["recover", "42", "--dispatch", "ctx_new"]) == 1
    assert f.address.read_bytes() == before


@pytest.mark.parametrize("recovered_worker", [{"restart": False}], indirect=True)
def test_recover_explains_how_to_continue_an_interrupted_worker(recovered_worker, capsys):
    f = recovered_worker
    f.runtime = "epoch_new"
    f.old["dispatch"]["status"] = "failed"
    f.old["worker"].update(state="failed", stage="settled")
    f.old["projection"]["outcome"] = "failed"
    assert ding.main(["recover", "42"]) == 1
    error = capsys.readouterr().err
    assert "same Worker Chat" in error and "ding recover 42" in error
    f.old["terminalResource"]["ownerDispatchId"] = "other"
    assert ding.main(["recover", "42"]) == 1
    assert "same Worker Chat" not in capsys.readouterr().err


@pytest.mark.parametrize("recovered_worker", [{"restart": False, "read": 0}], indirect=True)
def test_delivery_in_original_runtime_is_independent_of_worker_completion(recovered_worker):
    f = recovered_worker
    settle_worker(f)
    f.messages[0]["read"] = 1
    assert ding.main(["delivery", f.messages[0]["thread_id"]]) == 0
    assert ding.main(["release", "42"]) == 1
    assert f.sends == ["dispatch:ctx_old"]


def test_recovery_can_extend_a_confirmed_chain_after_another_restart(recovered_worker):
    f = recovered_worker
    middle = add_intermediate(f)
    tail = f.new
    f.new = middle
    for row in (f.old, middle):
        row["terminalResource"].update(priorOwnerDispatchIds=["ctx_old"], ownerDispatchId="ctx_mid")
        row["projection"]["resource"].update(ownerDispatchId="ctx_mid")
        row["handedOnTo"] = row["dispatch"]["followedBy"] = "ctx_mid" if row is f.old else None
    middle["projection"]["resource"]["state"] = "owned"
    middle["projection"]["stage"]["activity"] = "done"
    f.messages.append(worker_done(f, successor=True))
    assert ding.main(["recover", "42", "--dispatch", "ctx_mid"]) == 0
    f.new = tail
    middle["terminalResource"] = deepcopy(tail["terminalResource"])
    middle["projection"]["resource"].update(ownerDispatchId="ctx_new", state="transferred")
    middle["handedOnTo"] = middle["dispatch"]["followedBy"] = "ctx_new"
    settle_worker(f)
    f.messages.append(worker_done(f, successor=True))
    f.runtime = "epoch_later"
    assert ding.main(["recover", "42", "--dispatch", "ctx_new"]) == 0
    assert ding.main(["release", "42"]) == 0
    assert ding.main(["close", "42", "--dry-run"]) == 0


def missing_checkout(f):
    f.cwd.rename(f.cwd.parent / "saved")
    settle_worker(f)
    f.messages.append(worker_done(f, successor=True))


@pytest.mark.parametrize("recovered_worker", [{"restart": False}, {"restart": True}], indirect=True)
def test_completed_worker_without_checkout_can_only_hand_back(recovered_worker, capsys):
    f = recovered_worker
    intent, registered = f.intent.read_bytes(), copies.entries()
    missing_checkout(f)
    old = f.address.read_bytes()
    confirm = ["recover", "42", "--dispatch", "ctx_new"]
    if f.runtime == "epoch_new":
        assert ding.main(["release", "42"]) == 1
        assert ding.main(["recover", "42"]) == 0
        assert "handback only" in capsys.readouterr().out
        assert f.address.read_bytes() == old
        assert ding.main(confirm) == 0
        assert ding.main(confirm) == 0
    assert ding.main(["read", f.thread]) == 0
    assert "Verified result." in capsys.readouterr().out
    assert ding.main(["status", "--issue", "42"]) == 0
    assert json.loads(capsys.readouterr().out)["worktree_missing"] is True
    with pytest.raises(orca.ExecutorError):
        orca.executor_address(f.thread)
    assert ding.main(["send", f.thread, "--from", "Verifier", "Do not send"]) == 1
    assert ding.main(["close", "42", "--dry-run"]) == 1
    assert ding.main(["release", "42"]) == 0
    released = f.address.read_bytes()
    assert ding.main(["release", "42"]) == 0
    assert ding.main(["close", "42", "--dry-run"]) == 0
    assert "would close example/project#42" in capsys.readouterr().out
    assert f.address.read_bytes() == released and f.intent.read_bytes() == intent
    assert not f.cwd.exists() and copies.entries() == registered and orca.protects_copy(f.cwd)
    assert f.sends == ["dispatch:ctx_old"] and f.calls.count("worker-start") == 1 and len(f.comments) == 1
    f.messages.clear()
    assert ding.main(["close", "42", "--dry-run"]) == 1


@pytest.mark.parametrize("recovered_worker", [{"restart": False}], indirect=True)
def test_missing_checkout_refuses_another_ticket_on_the_same_chat(recovered_worker):
    f = recovered_worker
    missing_checkout(f)
    before = f.address.read_bytes()
    other = str(uuid4())
    ding.save_dispatch(orca.executor_path(other), dict(json.loads(before), thread_id=other,
                                                     ticket=43, session_id="another_handle"))
    assert ding.main(["read", f.thread]) == 1
    assert ding.main(["release", "42"]) == 1
    assert ding.main(["close", "42", "--dry-run"]) == 1
    assert f.address.read_bytes() == before


@pytest.mark.parametrize("recovered_worker", [{"read": 0}], indirect=True)
def test_missing_checkout_keeps_message_and_job_checks(recovered_worker, monkeypatch):
    f = recovered_worker
    missing_checkout(f)
    assert ding.main(["recover", "42", "--dispatch", "ctx_new"]) == 0
    assert ding.main(["release", "42"]) == 1
    f.messages[0]["read"] = 1
    assert ding.main(["delivery", f.messages[0]["thread_id"]]) == 0
    f.panes = f"training\t0\tpython\t{f.cwd} (deleted)\n"
    assert ding.main(["release", "42"]) == 1
    f.panes = ""
    run = {"thread_id": f.thread, "cwd": str(f.cwd)}
    with monkeypatch.context() as patch:
        patch.setattr(ding, "registered_runs", lambda **kw: [run])
        patch.setattr(ding, "_run_result", lambda *args, **kw: ding.RunResult("lost"))
        assert ding.main(["release", "42"]) == 1
    assert ding.main(["release", "42"]) == 0
    assert f.sends == ["dispatch:ctx_old"]
    f.panes = f"training\t0\tpython\t{f.cwd} (deleted)\n"
    assert ding.main(["close", "42", "--dry-run"]) == 1


@pytest.mark.parametrize("case", ["working", "finishing", "missing_done", "conflicting_done", "wrong_instance",
                                  "dangling_link", "unregistered", "wrong_owner", "unreachable"])
def test_missing_checkout_refuses_unverified_completion(recovered_worker, monkeypatch, case):
    f = recovered_worker
    active = deepcopy(f.new)
    missing_checkout(f)
    if case == "working":
        f.new = active
    elif case == "finishing":
        f.new["projection"]["stage"]["activity"] = "working"
    elif case == "missing_done":
        f.messages.clear()
    elif case == "conflicting_done":
        f.messages.append(worker_done(f, successor=True))
    elif case == "wrong_instance":
        f.cwd.mkdir()
        f.worktree["instanceId"] = "replacement"
    elif case == "dangling_link":
        f.cwd.symlink_to(f.cwd.parent / "absent")
    elif case == "unregistered":
        monkeypatch.setattr(copies, "entries", list)
    elif case == "wrong_owner":
        entry, = copies.entries()
        monkeypatch.setattr(copies, "entries", lambda: [dict(entry, recorded_by="someone_else")])
    elif case == "unreachable":
        def unreachable(**kwargs):
            raise ValueError("Orca runtime unavailable")
        monkeypatch.setattr(orca, "local_status", unreachable)
    before = f.address.read_bytes()
    assert ding.main(["recover", "42"]) == 1
    assert ding.main(["recover", "42", "--dispatch", "ctx_new"]) == 1
    assert ding.main(["release", "42"]) == 1
    assert ding.main(["close", "42", "--dry-run"]) == 1
    assert f.address.read_bytes() == before


@pytest.mark.parametrize("recovered_worker", [{"main": True}], indirect=True)
def test_missing_main_checkout_stays_blocked(recovered_worker):
    f = recovered_worker
    missing_checkout(f)
    assert ding.main(["recover", "42", "--dispatch", "ctx_new"]) == 1
    assert ding.main(["release", "42"]) == 1
    assert ding.main(["close", "42", "--dry-run"]) == 1


@pytest.mark.parametrize("recovered_worker", [{"restart": False}], indirect=True)
def test_missing_checkout_after_restart_needs_no_follow_up(recovered_worker):
    f = recovered_worker
    missing_checkout(f)
    f.runtime = "another_runtime"
    status = orca.executor_status(f.repo, f.ticket, f.thread)
    assert status.worktree_missing and status.state == "done"
    assert ding.main(["release", "42"]) == 0
    assert ding.main(["close", "42", "--dry-run"]) == 0


@pytest.mark.parametrize("recovered_worker", [{"restart": False}], indirect=True)
def test_deleted_after_handback_still_requires_matching_completion(recovered_worker):
    f = recovered_worker
    settle_worker(f)
    f.messages.append(worker_done(f, successor=True))
    assert ding.main(["release", "42"]) == 0
    f.cwd.rename(f.cwd.parent / "saved")
    assert ding.main(["close", "42", "--dry-run"]) == 0
    f.old["projection"]["resource"]["ownerDispatchId"] = "ctx_elsewhere"
    assert ding.main(["close", "42", "--dry-run"]) == 1


def test_path_reuse_cannot_reactivate_a_handback_only_worker(recovered_worker):
    f = recovered_worker
    missing_checkout(f)
    assert ding.main(["recover", "42", "--dispatch", "ctx_new"]) == 0
    f.cwd.mkdir()
    assert ding.main(["release", "42"]) == 1
    assert ding.main(["close", "42", "--dry-run"]) == 1
    with pytest.raises(orca.ExecutorError):
        orca.executor_address(f.thread)


def test_path_reappears_during_confirmation(recovered_worker, monkeypatch):
    f = recovered_worker
    missing_checkout(f)
    old = f.address.read_bytes()
    metadata = orca._metadata

    def replace_path(*args, **kwargs):
        result = metadata(*args, **kwargs)
        if args[:2] == ("orchestration", "inbox"):
            f.cwd.mkdir()
        return result

    monkeypatch.setattr(orca, "_metadata", replace_path)
    assert ding.main(["recover", "42", "--dispatch", "ctx_new"]) == 1
    assert f.address.read_bytes() == old and f.cwd.exists()


def test_close_rechecks_the_missing_path_after_job_checks(recovered_worker, monkeypatch):
    f = recovered_worker
    missing_checkout(f)
    assert ding.main(["recover", "42", "--dispatch", "ctx_new"]) == 0
    assert ding.main(["release", "42"]) == 0
    run = subprocess.run

    def recreate(argv, **kwargs):
        if argv[:2] == ["tmux", "list-panes"]:
            f.cwd.mkdir()
        return run(argv, **kwargs)

    monkeypatch.setattr(subprocess, "run", recreate)
    assert ding.main(["close", "42", "--dry-run"]) == 1
    assert f.cwd.exists()


def fail_worker(f):
    f.new["dispatch"].update(status="failed", completedAt="now", capabilityRevokedAt="now")
    f.new["worker"].update(state="failed", stage="settled")
    f.new["projection"].update(outcome="failed", stage={"activity": "done"})
    f.messages.append(worker_done(f, successor=True, outcome="failed"))


@pytest.mark.parametrize("recovered_worker", [{"restart": False}], indirect=True)
@pytest.mark.parametrize("busy", [False, True])
@pytest.mark.parametrize("query", ["worktree", "worker-show"])
@pytest.mark.parametrize("fault,failures", [
    ("timeout", 1), ("timeout", 3), ("timeout", 4),
    ("unavailable", 1), ("unavailable", 4), ("restart", 1),
])
def test_exited_job_rechecks_the_original_worker_before_waking(
        recovered_worker, monkeypatch, busy, query, fault, failures):
    from dkitchen import orca_mail, watch

    f = recovered_worker
    record = f.cwd / "job.jsonl"
    run = subprocess.run
    jobs, attempts, delayed, faults = [], [], [], []
    probe = ["orca", "worktree", "show"] if query == "worktree" else ["orca", "orchestration", "worker-show"]

    def exit_job(*args, **kwargs):
        jobs.append(True)
        return 7, None

    def cli(argv, **kwargs):
        if argv[:3] == ["orca", "orchestration", "send"]:
            attempts.append(argv[argv.index("--thread-id") + 1])
            if busy and len(attempts) == 1:
                data = {"ok": False, "_meta": {"runtimeId": f.runtime},
                        "error": {"code": "recipient_busy", "data": {"effectsApplied": False, "hold": "busy"}}}
                raise subprocess.CalledProcessError(1, argv, output=json.dumps(data).encode())
        if jobs and (not busy or attempts) and argv[:3] == probe and len(faults) < failures:
            faults.append(True)
            if fault == "timeout":
                raise subprocess.TimeoutExpired(argv, kwargs["timeout"], output="private probe details")
            data = {"ok": False, "_meta": {"runtimeId": None},
                    "error": {"code": "runtime_unavailable", "data": {"requestSent": False}}}
            raise subprocess.CalledProcessError(1, argv, output=json.dumps(data).encode())
        if fault == "restart" and faults and argv[:3] == probe:
            f.runtime = "epoch_new"
        return run(argv, **kwargs)

    monkeypatch.setattr(ding, "task_exit_code", exit_job)
    monkeypatch.setattr(orca_mail, "sleep", delayed.append)
    monkeypatch.setattr(subprocess, "run", cli)
    assert ding.main(["run", f.thread, "--record", str(record), "--message", "private job", "--", "task"]) == 7
    exited, *_, wake = map(json.loads, record.read_bytes().splitlines())
    delivered = failures < 4 and fault != "restart"
    assert len(jobs) == 1 and len(faults) == failures
    assert delayed == ([2] if busy else []) + [1, 2, 4][:failures]
    assert attempts == [exited["client_message_id"]] * (int(busy) + int(delivered))
    alerts = watch.pending_wake_alerts(f.repo, set(), set())
    if delivered:
        assert wake["wait_state"] == "done" and not alerts
    else:
        if fault == "restart":
            assert wake["runtime_changed"] is True and "probe_exhausted" not in wake
            assert "runtime changed" in alerts[exited["run_id"]]
        else:
            assert wake["probe_exhausted"] is True and "runtime_changed" not in wake
        assert wake["wait_state"] == ("refused" if busy else "not_sent")
        assert list(alerts) == [exited["run_id"]]
        assert "exit 7" in alerts[exited["run_id"]] and "private" not in str(alerts)
        assert ding.check_delivery(wake["client_message_id"], record, None)["state"] == wake["wait_state"]
        assert ding.main(["release", "42"]) == 1
    settle_worker(f)
    f.messages.append(worker_done(f, successor=True))
    assert ding.main(["release", "42"]) == 0
    assert ding.main(["close", "42", "--dry-run"]) == 0


@pytest.mark.parametrize("recovered_worker", [{"restart": False}], indirect=True)
@pytest.mark.parametrize("case", [
    "busy", "refused", "settled", "write_error", "send_unavailable", "send_restart", "inbox_restart",
])
def test_job_wake_records_the_last_provable_outcome(recovered_worker, case, monkeypatch, capsys):
    from dkitchen import orca_mail, watch

    f = recovered_worker
    record = f.cwd / "job.jsonl"
    attempts, delays = [], []
    run, append = subprocess.run, ding.append_jsonl

    def exit_job(*args, **kwargs):
        if case == "settled":
            settle_worker(f)
            f.messages.append(worker_done(f, successor=True))
        return 7, None

    def submit(argv, **kwargs):
        if argv[:3] == ["orca", "orchestration", "send"]:
            attempts.append(argv[argv.index("--thread-id") + 1])
            if case == "send_unavailable":
                data = {"ok": False, "_meta": {"runtimeId": None}, "error": {"code": "runtime_unavailable"}}
                raise subprocess.CalledProcessError(1, argv, output=json.dumps(data).encode())
            if len(attempts) == 1 and case in ("busy", "refused"):
                code = "recipient_busy" if case == "busy" else "recipient_unreachable"
                data = {"ok": False, "_meta": {"runtimeId": f.runtime},
                        "error": {"code": code, "data": {"effectsApplied": False, "hold": "busy"}}}
                raise subprocess.CalledProcessError(1, argv, output=json.dumps(data).encode())
        result = run(argv, **kwargs)
        if attempts and case == f"{argv[2]}_restart":
            result.stdout = json.dumps(dict(json.loads(result.stdout), _meta={"runtimeId": "epoch_new"})).encode()
        return result

    def save(path, row):
        if case == "write_error" and row["event"] == "orca_request":
            raise OSError("lost local request receipt")
        append(path, row)

    monkeypatch.setattr(subprocess, "run", submit)
    monkeypatch.setattr(orca_mail, "sleep", delays.append)
    monkeypatch.setattr(ding, "task_exit_code", exit_job)
    monkeypatch.setattr(ding, "append_jsonl", save)
    assert ding.main(["run", f.thread, "--record", str(record), "--message", "Job exited", "--", "task"]) == 7
    exited, *_, wake = map(json.loads, record.read_bytes().splitlines())
    assert exited["exit_code"] == 7 and exited["orca_binding"] == wake["orca_binding"]
    assert wake["client_message_id"] == exited["client_message_id"]
    assert attempts == [wake["client_message_id"]] * {"busy": 2, "settled": 0}.get(case, 1)
    assert bool(delays) == (case == "busy")
    expected = {"busy": "done", "refused": "refused", "settled": "not_sent"}
    assert wake["wait_state"] == expected.get(case, "unknown")
    assert not watch.pending_wake_alerts(f.repo, set(), set())
    if case == "refused":
        assert wake["refusal_code"] == "recipient_unreachable"
    if case in ("refused", "settled"):
        assert ding.check_delivery(wake["client_message_id"], record, None)["state"] == expected[case]
    if case != "settled":
        settle_worker(f)
        f.messages.append(worker_done(f, successor=True))
    capsys.readouterr()
    assert ding.main(["release", "42"]) == (0 if case in expected else 1)
    output = capsys.readouterr().out
    assert ("exit 7" in output) == (case in ("settled", "refused"))


@pytest.mark.parametrize("recovered_worker", [{"restart": False}], indirect=True)
@pytest.mark.parametrize("case", ["duplicate_read", "conflicting_read", "legacy_write_error"])
def test_only_consistent_job_reads_reconcile_a_delivery(recovered_worker, case, monkeypatch):
    f = recovered_worker
    record = f.cwd / "job.jsonl"
    monkeypatch.setattr(ding, "task_exit_code", lambda *args, **kwargs: (0, None))
    assert ding.main(["run", f.thread, "--record", str(record), "--message", "Job exited", "--", "task"]) == 0
    exited, request, read = map(json.loads, record.read_bytes().splitlines())
    if case == "legacy_write_error":
        # Older writers recorded a failed notification when saving orca_request failed after sending.
        record.write_text(json.dumps(exited) + "\n")
        ding.append_jsonl(record, {k: exited[k] for k in ("run_id", "thread_id", "client_message_id", "orca_binding")}
                          | {"event": "notification", "outcome": "failed", "error": "write failed"})
    else:
        record.write_text(json.dumps(exited) + "\n" + json.dumps(request) + "\n")
    client = exited["client_message_id"]
    assert ding.check_delivery(client, record, None)["state"] == "done"
    if case != "legacy_write_error":
        if case == "conflicting_read":
            read["message_id"] = "msg_other"
        ding.append_jsonl(record, read)
    settle_worker(f)
    f.messages.append(worker_done(f, successor=True))
    assert ding.main(["release", "42"]) == (1 if case == "conflicting_read" else 0)


def missed_wake(f, code=0, *, refused=True, error=None):
    """The original job format pinned the Worker on task_exit before checking the wake route."""
    record = f.cwd / f"{uuid4()}.jsonl"
    binding = json.loads(f.address.read_bytes())
    with ding.registered_run(f.thread, record) as run_id:
        ids = {"run_id": run_id, "thread_id": f.thread, "client_message_id": str(uuid4())}
        ding.append_jsonl(record, dict(ids, event="task_exit", orca_binding=binding, exit_code=code,
                                      message="Job finished", error=None, timestamp_ns=time.time_ns()))
        wake = dict(ids, event="notification", outcome="failed", timestamp_ns=time.time_ns())
        if refused:
            wake.update(orca_binding=binding, wait_state="refused",
                        error="Orca refused the handoff. Nothing was delivered.")
        else:
            wake["error"] = error or "Orca worker moved, changed or is unavailable"
        ding.append_jsonl(record, wake)
    return record


@pytest.mark.parametrize("recovered_worker", [{"restart": False}, {}], indirect=True)
def test_release_lists_exited_jobs_with_missed_wakes_after_worker_done(recovered_worker, capsys):
    f = recovered_worker
    codes = [0, 255, 0, 0, 0]
    records = [missed_wake(f, code, refused=i < 4) for i, code in enumerate(codes)]
    original = [record.read_bytes() for record in records]
    if f.new is not f.old:
        assert ding.main(["release", "42"]) == 1
        assert ding.main(["recover", "42", "--dispatch", "ctx_new"]) == 0
    settle_worker(f)
    assert ding.main(["release", "42"]) == 1
    f.messages.append(worker_done(f, successor=True))
    assert ding.main(["close", "42", "--dry-run"]) == 1
    capsys.readouterr()
    assert ding.main(["release", "42"]) == 0
    lines = capsys.readouterr().out.splitlines()
    for run, code in zip(ding.registered_runs(), codes, strict=True):
        assert any(run["run_id"] in line and f"exit {code}" in line for line in lines)
    assert ding.main(["close", "42", "--dry-run"]) == 0
    assert [record.read_bytes() for record in records] == original
    assert f.sends == ["dispatch:ctx_old"]
    f.messages.pop()
    assert ding.main(["close", "42", "--dry-run"]) == 1


@pytest.mark.parametrize("recovered_worker", [{"restart": False}, {}], indirect=True)
def test_legacy_wake_stopped_before_submission(recovered_worker, capsys):
    f = recovered_worker
    if f.old is f.new:
        missed_wake(f, refused=False, error="Failed Orca Worker is read-only. Check ding status before handback")
        fail_worker(f)
        assert ding.main(["release", "42", "--failed"]) == 0
    else:
        missed_wake(f, refused=False, error="Orca executor changed during job")
        assert ding.main(["recover", "42", "--dispatch", "ctx_new"]) == 0
        settle_worker(f)
        f.messages.append(worker_done(f, successor=True))
        assert ding.main(["release", "42"]) == 0
    assert "wake not_sent" in capsys.readouterr().out


@pytest.mark.parametrize("case", ["task_id", "runtime_id", "session_id", "instance_id", "run_id", "unknown"])
def test_recovery_requires_matching_previous_wake_evidence(recovered_worker, case):
    f = recovered_worker
    record = missed_wake(f)
    exited, wake = map(json.loads, record.read_bytes().splitlines())
    if case == "unknown":
        wake.update(outcome="unknown", wait_state="unknown", error="Unconfirmed")
    else:
        for event in (exited, wake):
            event["orca_binding"][case] = "unrelated"
    record.write_text("".join(json.dumps(event) + "\n" for event in (exited, wake)))
    assert ding.main(["recover", "42", "--dispatch", "ctx_new"]) == 0
    settle_worker(f)
    f.messages.append(worker_done(f, successor=True))
    original = f.address.read_bytes()
    assert ding.main(["release", "42"]) == 1
    assert f.address.read_bytes() == original


@pytest.mark.parametrize("recovered_worker", [{"restart": False}], indirect=True)
@pytest.mark.parametrize("case", [
    "unknown", "other_ticket", "old_dispatch", "wrong_recipient", "wrong_client", "unproven",
    "after_send", "duplicate", "conflict", "trailing_request", "no_exit", "running", "failed_unknown",
    "unsupported_code", "contradiction", "effects", "native_success", "other_success", "truncated",
    "probe_unknown", "probe_no_refusal", "probe_malformed", "runtime_unknown", "both_probes",
])
def test_one_unverified_job_blocks_handback_despite_other_missed_wakes(recovered_worker, case):
    f = recovered_worker
    original = f.address.read_bytes()
    missed_wake(f)
    if case == "running":
        settle_worker(f)
        f.messages.append(worker_done(f, successor=True))
        with ding.registered_run(f.thread, f.cwd / "live.jsonl"):
            assert ding.main(["release", "42"]) == 1
        assert f.address.read_bytes() == original
        return
    record = missed_wake(f, refused=case != "unproven")
    exited, wake = map(json.loads, record.read_bytes().splitlines())
    events = [exited, wake]
    if case in ("unknown", "failed_unknown"):
        wake.update(outcome="unknown", wait_state="unknown", error="Unconfirmed")
    elif case in {"other_ticket", "old_dispatch"}:
        for event in events:
            event["orca_binding"].update({"ticket": 43} if case == "other_ticket" else {"dispatch_id": "stale"})
    elif case == "wrong_recipient":
        wake["orca_binding"]["session_id"] = "another_worker"
    elif case == "wrong_client":
        wake["client_message_id"] = str(uuid4())
    elif case == "unproven":
        wake["error"] = "Delivery failed"
    elif case == "after_send":
        del wake["wait_state"]
        wake["error"] = "Orca worker moved, changed or is unavailable"
    elif case == "probe_unknown":
        wake.update(probe_exhausted=True, wait_state="unknown")
    elif case == "probe_no_refusal":
        wake.update(probe_exhausted=True)
    elif case == "probe_malformed":
        wake.update(probe_exhausted=1, refusal_code="recipient_busy")
    elif case == "runtime_unknown":
        wake.update(runtime_changed=True, wait_state="unknown")
    elif case == "both_probes":
        wake.update(runtime_changed=True, probe_exhausted=True, refusal_code="recipient_busy")
    elif case == "unsupported_code":
        wake["refusal_code"] = "unknown"
    elif case == "contradiction":
        wake.update(wait_state="not_sent", refusal_code="recipient_busy")
    elif case == "effects":
        wake["effectsApplied"] = True
    elif case == "native_success":
        events.append(dict(wake, outcome="started"))
    elif case == "other_success":
        events.append(dict(wake, outcome="accepted", wait_state="done", wait_outcome="success",
                           request_id=wake["client_message_id"], client_message_id=str(uuid4()), message_id="msg_other"))
    elif case == "duplicate":
        events.append(wake)
    elif case == "conflict":
        events.insert(1, dict(wake, outcome="unknown", wait_state="unknown"))
    elif case == "trailing_request":
        events.append(dict(wake, event="orca_request", outcome="accepted", wait_state="unknown",
                           request_id=wake["client_message_id"], message_id="msg_job", error=None))
    elif case == "no_exit":
        events.pop(0)
    record.write_text("".join(json.dumps(event) + "\n" for event in events))
    if case == "truncated":
        with record.open("a") as out:
            out.write('{"event":')
    if case == "failed_unknown":
        fail_worker(f)
        assert ding.main(["release", "42", "--failed"]) == 1
    else:
        settle_worker(f)
        f.messages.append(worker_done(f, successor=True))
        assert ding.main(["release", "42"]) == 1
    assert f.address.read_bytes() == original


@pytest.mark.parametrize("recovered_worker", [{"restart": False}, {"main": True}], indirect=True)
@pytest.mark.parametrize("missed", [False, True])
def test_failed_worker_requires_explicit_handback(recovered_worker, capsys, missed):
    f = recovered_worker
    record = missed_wake(f, 12) if missed else None
    fail_worker(f)
    if f.old is not f.new:
        f.messages.append(worker_done(f, successor=False))
        f.new["observation"]["status"] = "exited"
        f.new["projection"]["stage"]["activity"] = "unknown"
        assert ding.main(["release", "42", "--failed"]) == 1
        assert ding.main(["recover", "42", "--dispatch", "ctx_new"]) == 0
    capsys.readouterr()
    assert ding.main(["status", f.thread]) == 0
    assert json.loads(capsys.readouterr().out)["type"] == "failed"
    assert ding.main(["read", f.thread]) == 1
    assert ding.main(["release", "42"]) == 1
    assert "--failed" in capsys.readouterr().err
    assert ding.main(["close", "42", "--dry-run"]) == 1
    assert ding.main(["send", f.thread, "--from", "Verifier", "resume"]) == 1
    assert ding.main(["release", "42", "--failed"]) == 0
    if record is not None:
        output = capsys.readouterr().out
        assert str(record) in output and "exit 12" in output
    saved = f.address.read_bytes()
    assert json.loads(saved)["failed_receipt"] == "done_" + f.new["dispatch"]["id"]
    assert ding.main(["release", "42", "--failed"]) == 0
    assert saved == f.address.read_bytes()
    assert ding.main(["close", "42", "--dry-run"]) == 0
    assert f.sends == ["dispatch:ctx_old"] and len(f.comments) == 1
    f.messages[1]["id"] = "changed"
    assert ding.main(["close", "42", "--dry-run"]) == 1


@pytest.mark.parametrize("recovered_worker", [{"restart": False}], indirect=True)
@pytest.mark.parametrize("case", ["open", "success", "working", "stale", "missing", "duplicate", "wrong", "job"])
def test_failed_handback_refuses_unverified_or_busy_worker(recovered_worker, case):
    f = recovered_worker
    original = f.address.read_bytes()
    if case == "success":
        settle_worker(f)
        f.messages.append(worker_done(f, successor=True))
    elif case != "open":
        fail_worker(f)
        if case == "working":
            f.new["projection"]["stage"]["activity"] = "working"
        elif case == "stale":
            f.new["projection"]["evidence"]["liveStatus"] = "stale"
        elif case == "missing":
            f.messages.pop()
        elif case == "duplicate":
            f.messages.append(f.messages[-1])
        elif case == "wrong":
            f.messages[-1] = worker_done(f, successor=True)
        elif case == "job":
            f.panes = f"issue42\t0\tpython\t{f.cwd}\n"
    assert ding.main(["release", "42", "--failed"]) == 1
    assert f.address.read_bytes() == original


@pytest.mark.parametrize("recovered_worker", [{"restart": False, "read": 0}], indirect=True)
def test_failure_after_restart_needs_original_delivery(recovered_worker):
    f = recovered_worker
    fail_worker(f)
    f.runtime = "epoch_new"
    assert ding.main(["release", "42", "--failed"]) == 1
    f.messages[0]["read"] = 1
    assert ding.main(["delivery", f.messages[0]["thread_id"]]) == 0
    assert ding.main(["release", "42", "--failed"]) == 0
    assert f.sends == ["dispatch:ctx_old"]
