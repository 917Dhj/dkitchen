"""Replay supervised Worker receipts without starting agents or consuming mail."""
import json
import subprocess
import time

import pytest

from dkitchen import orca, orca_bridge, orca_worker


def scenario(monkeypatch, cwd, executor="codex", mode="structured"):
    agent = "antigravity" if executor == "agy" else executor
    tree = "repo::" + str(cwd)
    chat = "chat-1" if mode == "structured" else None
    handle, process = ("structworker_1", "structured:chat-1") if chat else ("term_1", "pty:1")
    binding = {"executor": executor, "cwd": str(cwd), "worktree_id": tree, "runtime_id": "rt", "name": "Ticket 7",
               "thread_id": "ticket-id", "pending": False, "released": False}
    terminal = {"kind": "terminal", "role": "agent", "action": "created", "id": handle}
    if chat:
        terminal["sessionId"] = chat
    start = {
        "state": "ready", "stage": "input_accepted", "turnStart": "observed", "keptOpen": True, "mode": {"mode": mode},
        "runId": "run_1", "taskId": "task_1", "dispatchId": "ctx_1", "mutation": {"requestId": "request", "replayed": False},
        "launch": {"requested": {"agent": agent}, "effective": {"agent": agent}},
        "effects": [{"kind": "worktree", "action": "reused", "id": tree}, terminal,
                    {"kind": "dispatch_input", "role": "agent", "id": handle, "state": "accepted"}],
    }
    show = {
        "dispatch": {"id": "ctx_1", "runId": "run_1", "taskId": "task_1", "status": "dispatched", "assigneeHandle": handle,
                      "hostScope": {"kind": "local", "hostId": "local"}, "processIncarnation": process,
                      "capabilityRevokedAt": None, "followedBy": None},
        "worker": {
            "dispatchId": "ctx_1", "runtimeEpoch": "rt", "stage": "input_accepted", "state": "ready",
            "worktreeId": tree, "agentTerminalHandle": handle,
            "startOptions": {"mode": {"mode": mode}, "agent": agent, "resolvedWorktreeId": tree,
                             "worktree": "path:" + str(cwd)},
        },
        "observation": {"status": "live", "exactWorker": True},
        "terminalResource": {"ownershipState": "owned", "ownerDispatchId": "ctx_1", "terminalHandle": handle,
                              "endpointIncarnation": process, "endpointId": "rt", "worktreeId": tree},
        "projection": {"dispatchId": "ctx_1", "runId": "run_1", "taskId": "task_1",
                       "stage": {"activity": "working"}, "evidence": {"liveStatus": "fresh"}},
    }
    payload = json.dumps({"taskId": "task_1", "dispatchId": "ctx_1", "outcome": "succeeded"})
    done = {"type": "worker_done", "run_id": "run_1", "to_handle": "run:run_1", "from_handle": handle, "payload": payload,
            "body": "Verified change.", "id": "message", "read": 1}
    commands = {
        "worker-start": start, "worker-show": show, "inbox": {"messages": [done]},
        "status": {"target": {"kind": "local"}, "caller": {"live": True, "orcaSessionId": "orca_session_id:chat-1"},
                   "runtime": {"runtimeId": "rt", "reachable": True}},
        "show": {"terminal": {"handle": handle, "executionHostId": "local", "worktreeId": tree}},
    }
    calls = []

    def run(args, **kwargs):
        assert args[0] == "orca" and args[-3:] == ["--environment", "local", "--json"]
        assert "--from" not in args and "--retry-request" not in args
        command = args[1] if args[1] == "status" else args[2]
        if args[1] == "orchestration":
            assert "--full" in args
        if command == "worker-start":
            assert args[3:-4] == [
                "--worktree", "path:" + str(cwd), "--agent", agent, "--task-title", "Ticket 7", "--keep-open",
                "--spec-file", "-",
            ]
            assert kwargs["input"] == b"only on stdin"
        elif command == "inbox":
            assert args[3:5] == ["--run", "run_1"]
        elif command == "worker-show":
            assert args[3:5] == ["--dispatch", "ctx_1"]
        calls.append(command)
        data = {"ok": True, "result": commands[command], "_meta": {"runtimeId": "rt"}}
        return subprocess.CompletedProcess(args, 0, stdout=json.dumps(data).encode())

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.chdir(cwd)
    monkeypatch.setenv("ORCA_AGENT_SESSION_ID", "coordinator")
    monkeypatch.delenv("ORCA_TERMINAL_HANDLE", raising=False)
    monkeypatch.delenv("ORCA_STRUCTURED_SESSION", raising=False)
    return binding, commands, calls


def settle(commands):
    shown = commands["worker-show"]
    shown["worker"].update(state="succeeded", stage="settled")
    shown["dispatch"].update(status="completed", capabilityRevokedAt="now")
    shown["projection"].update(outcome="succeeded", stage={"activity": "done"})


def inspect_worker(binding):
    return orca_worker.status(binding, deadline=time.monotonic() + 3)


@pytest.mark.parametrize("executor", ["codex", "claude", "agy"])
@pytest.mark.parametrize("mode", ["structured", "terminal"])
def test_worker_uses_exact_checkout_authenticates_caller_and_waits_for_handover(monkeypatch, tmp_path, executor, mode):
    binding, commands, calls = scenario(monkeypatch, tmp_path, executor, mode)
    if mode == "terminal":
        monkeypatch.delenv("ORCA_AGENT_SESSION_ID")
        monkeypatch.setenv("ORCA_TERMINAL_HANDLE", "coordinator")
    binding.update(orca_worker.start(binding, "only on stdin"))
    assert calls == ["worker-start", "worker-show"]
    assert binding["mode"] == mode
    with pytest.raises(ValueError):
        orca_worker.verify(binding, caller=True)
    if mode == "structured":
        monkeypatch.setenv("ORCA_AGENT_SESSION_ID", binding["chat_id"])
    monkeypatch.setenv("ORCA_TERMINAL_HANDLE", binding["session_id"])
    orca_worker.verify(binding, caller=True)
    assert inspect_worker(binding).state == "working" and "inbox" not in calls
    settle(commands)
    with pytest.raises(ValueError):
        orca_worker.verify(binding)
    assert inspect_worker(binding).blocker == orca.HANDBACK_REQUIRED
    binding.update(released=True, pending=True)
    assert inspect_worker(binding).blocker
    binding.update(pending=False)
    assert inspect_worker(binding) == orca.ExecutorStatus("ticket-id", "done", "Ticket 7", str(tmp_path),
                                                         "Verified change.", None)
    assert calls.count("worker-start") == 1


def test_native_coordinator_uses_bridge_only_outside_orca(monkeypatch, tmp_path):
    binding, commands, calls = scenario(monkeypatch, tmp_path, "agy", "terminal")
    monkeypatch.delenv("ORCA_AGENT_SESSION_ID")
    monkeypatch.setattr(orca_bridge, "start", lambda *a: commands["worker-start"])
    assert orca_worker.start(binding, "bootstrap")["session_id"] == "term_1"
    assert calls == ["worker-show"]
    monkeypatch.setenv("ORCA_STRUCTURED_SESSION", "1")
    with pytest.raises(ValueError):
        orca_worker.start(binding, "bootstrap")
    assert calls == ["worker-show"]


@pytest.mark.parametrize("mutate", [
    lambda receipt: receipt.update(state="outcome_unknown"),
    lambda receipt: receipt.update(keptOpen=False),
    lambda receipt: receipt["mutation"].update(replayed=True),
    lambda receipt: receipt.update(turnStart="unobserved"),
    lambda receipt: receipt["effects"][0].update(action="created"),
    lambda receipt: receipt["effects"][1].update(action="reused"),
    lambda receipt: receipt["effects"][1].pop("sessionId"),
    lambda receipt: receipt["effects"][2].update(id="some-other-terminal"),
    lambda receipt: receipt["launch"]["effective"].update(agent="claude"),
    lambda receipt: receipt["effects"].append(receipt["effects"][1]),
])
def test_unconfirmed_launch_keeps_only_lookup_ids_without_retry(monkeypatch, tmp_path, mutate):
    binding, commands, calls = scenario(monkeypatch, tmp_path)
    mutate(commands["worker-start"])
    with pytest.raises(orca_worker.LaunchError) as error:
        orca_worker.start(binding, "only on stdin")
    assert error.value.pins == {"run_id": "run_1", "task_id": "task_1", "dispatch_id": "ctx_1", "request_id": "request"}
    assert calls == ["worker-start"]


@pytest.mark.parametrize("mutate", [
    lambda s: s.update(server={}),
    lambda s: s["dispatch"].update(followedBy="another"),
    lambda s: s["dispatch"].update(processIncarnation="other"),
    lambda s: s["worker"].update(runtimeEpoch="new"),
    lambda s: s["worker"].update(agentTerminalHandle="other"),
    lambda s: s["worker"]["startOptions"].update(agent="claude"),
    lambda s: s["worker"]["startOptions"].update(resolvedWorktreeId="other"),
    lambda s: s["worker"]["startOptions"].update(mode={"mode": "terminal"}),
    lambda s: s["terminalResource"].update(ownerDispatchId="superseding"),
    lambda s: s["observation"].update(exactWorker=False),
    lambda s: s["observation"].update(status="missing"),
])
def test_worker_change_blocks_claim_sends_and_handback(monkeypatch, tmp_path, mutate):
    binding, commands, calls = scenario(monkeypatch, tmp_path)
    binding.update(orca_worker.start(binding, "only on stdin"))
    mutate(commands["worker-show"])
    with pytest.raises(ValueError):
        orca_worker.verify(binding)
    settle(commands)
    with pytest.raises(ValueError):
        inspect_worker(binding)
    assert "inbox" not in calls


@pytest.mark.parametrize("mutate", [
    lambda m: m.clear(),
    lambda m: m.extend(m),
    lambda m: m[0].update(run_id="run_2"),
    lambda m: m[0].pop("id"),
    lambda m: m[0].update(type="status"),
    lambda m: m[0].update(from_handle="other"),
    lambda m: m[0].update(to_handle="run:other"),
    lambda m: m[0].update(payload='{"taskId":"task_1","dispatchId":"other","outcome":"succeeded"}'),
    lambda m: m[0].update(payload='{"taskId":"task_1","dispatchId":"ctx_1","outcome":"failed"}'),
    lambda m: m[0].update(payload='{"taskId":"other","dispatchId":"ctx_1","outcome":"succeeded"}'),
    lambda m: m[0].update(payload='{"outcome":"failed","outcome":"succeeded"}'),
])
def test_handback_requires_unique_matching_success_even_when_released(monkeypatch, tmp_path, mutate):
    binding, commands, _ = scenario(monkeypatch, tmp_path)
    binding.update(orca_worker.start(binding, "only on stdin"), released=True)
    settle(commands)
    mutate(commands["inbox"]["messages"])
    with pytest.raises(ValueError):
        inspect_worker(binding)


def test_worker_done_before_final_turn_and_after_exact_exit(monkeypatch, tmp_path):
    binding, commands, calls = scenario(monkeypatch, tmp_path)
    binding.update(orca_worker.start(binding, "only on stdin"))
    settle(commands)
    shown = commands["worker-show"]
    shown["projection"]["stage"]["activity"] = "working"
    assert inspect_worker(binding).state == "working" and "inbox" not in calls
    shown["projection"]["stage"]["activity"] = "unknown"
    shown["projection"]["evidence"]["liveStatus"] = "unavailable"
    with pytest.raises(ValueError):
        inspect_worker(binding)
    shown["observation"].update(status="exited")
    assert inspect_worker(binding).blocker == orca.HANDBACK_REQUIRED
    with pytest.raises(ValueError):
        orca_worker.verify(binding)
    shown["observation"].update(exactWorker=False)
    with pytest.raises(ValueError):
        inspect_worker(binding)


def test_caller_identity_and_lookup_deadline(monkeypatch, tmp_path):
    binding, commands, calls = scenario(monkeypatch, tmp_path)
    binding.update(orca_worker.start(binding, "only on stdin"))
    with pytest.raises(ValueError):
        orca_worker.status(binding, deadline=0)
    assert calls == ["worker-start", "worker-show"]
    monkeypatch.setenv("ORCA_AGENT_SESSION_ID", binding["chat_id"])
    commands["status"]["caller"].update(live=False)
    with pytest.raises(ValueError):
        orca_worker.verify(binding, caller=True)
    commands["status"]["caller"].update(live=True)
    monkeypatch.chdir(tmp_path.parent)
    with pytest.raises(ValueError):
        orca_worker.verify(binding, caller=True)


def test_manual_handback_checks_the_original_terminal_in_the_same_runtime(monkeypatch, tmp_path):
    binding, _, _ = scenario(monkeypatch, tmp_path, mode="terminal")
    binding.update(orca_worker.start(binding, "only on stdin"))
    runtime = "rt"

    def missing(argv, **kwargs):
        if argv[1] == "orchestration":
            assert argv[2:5] == ["worker-show", "--dispatch", "ctx_1"]
            code = "dispatch_not_found"
        else:
            assert argv[1:5] == ["terminal", "show", "--terminal", "term_1"]
            code = "terminal_handle_stale"
        reply = {"ok": False, "error": {"code": code}, "_meta": {"runtimeId": runtime}}
        raise subprocess.CalledProcessError(1, argv, output=json.dumps(reply).encode())

    monkeypatch.setattr(subprocess, "run", missing)
    orca_worker.check_inactive(binding, runtime, deadline=time.monotonic() + 3)
    runtime = "another_runtime"
    with pytest.raises(ValueError):
        orca_worker.check_inactive(binding, "rt", deadline=time.monotonic() + 3)
    with pytest.raises(orca.ExecutorError, match="restart"):
        orca_worker.check_inactive(binding, runtime, deadline=time.monotonic() + 3)


def test_nonzero_start_saves_only_local_lookup_ids(monkeypatch, tmp_path):
    binding, _commands, _calls = scenario(monkeypatch, tmp_path)

    def unconfirmed(argv, **kw):
        result = {"runId": "run_1", "taskId": "task_1", "dispatchId": "ctx_1", "state": "outcome_unknown",
                  "mutation": {"requestId": "request"}, "spec": "private"}
        reply = {"ok": True, "result": result, "_meta": {"runtimeId": "rt"}}
        raise subprocess.CalledProcessError(1, argv, output=json.dumps(reply).encode())

    monkeypatch.setattr(subprocess, "run", unconfirmed)
    with pytest.raises(orca_worker.LaunchError) as error:
        orca_worker.start(binding, "private")
    assert error.value.pins == {"run_id": "run_1", "task_id": "task_1", "dispatch_id": "ctx_1",
                                "request_id": "request"}
    assert "private" not in str(error.value)
