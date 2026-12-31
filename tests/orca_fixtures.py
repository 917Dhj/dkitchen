"""Isolated Worker dispatch, recovery and handback fixtures."""

import json
import subprocess
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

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


def fail_worker(f):
    f.new["dispatch"].update(status="failed", completedAt="now", capabilityRevokedAt="now")
    f.new["worker"].update(state="failed", stage="settled")
    f.new["projection"].update(outcome="failed", stage={"activity": "done"})
    f.messages.append(worker_done(f, successor=True, outcome="failed"))
