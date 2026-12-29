"""Use a supervised Orca Dispatch as a ticket executor on an existing checkout."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

from dkitchen import orca


def _ids(result: dict) -> dict:
    mutation = result.get("mutation")
    return {"run_id": result.get("runId"), "task_id": result.get("taskId"), "dispatch_id": result.get("dispatchId"),
            "request_id": mutation.get("requestId") if isinstance(mutation, dict) else None}


class LaunchError(orca.ExecutorError):
    """Preserve lookup IDs for manual reconciliation without saving arbitrary CLI text."""

    def __init__(self, result: dict):
        super().__init__("Cannot verify Orca worker launch")
        self.pins = {k: v for k, v in _ids(result).items() if orca._identifier(v)}


def _provider(binding: dict) -> str:
    agent = binding.get("executor")
    if agent not in ("codex", "claude", "agy"):
        raise orca.ExecutorError("Unknown Orca worker provider")
    return "antigravity" if agent == "agy" else agent


def _object(row: dict, field: str) -> dict:
    value = row.get(field)
    if not isinstance(value, dict):
        raise orca.ExecutorError("Incomplete Orca worker metadata")
    return value


def _remaining(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise orca.ExecutorError("Orca worker verification timed out")
    return left


def start_here(binding: dict, spec: str) -> dict:
    """Use the caller's own coordinator. Never supply --from or retry a mutation."""
    if not (os.environ.get("ORCA_AGENT_SESSION_ID") or os.environ.get("ORCA_TERMINAL_HANDLE")):
        raise orca.ExecutorError("Orca worker requires a coordinator")
    result, _ = orca._metadata(
        "orchestration", "worker-start", "--worktree", "path:" + binding["cwd"],
        "--agent", _provider(binding), "--task-title", binding["name"], "--keep-open",
        "--spec-file", "-", "--full", runtime_id=binding["runtime_id"], input_text=spec, timeout=125,
    )
    return result


def _check_pins(binding: dict) -> None:
    if (not all(orca._identifier(binding.get(k)) for k in ("run_id", "task_id", "dispatch_id", "session_id", "request_id"))
            or binding.get("mode") not in ("structured", "terminal")
            or (binding["mode"] == "structured" and not orca._identifier(binding.get("chat_id")))
            or (binding["mode"] == "terminal" and binding.get("chat_id") is not None)):
        raise orca.ExecutorError("Invalid Orca worker binding")


def receipt(binding: dict, result: dict) -> dict:
    """The worker must own a newly created endpoint in the exact reused checkout."""
    launch = _object(result, "launch")
    agent = _provider(binding)
    mode = _object(result, "mode").get("mode")
    effects = orca._rows(result, "effects")
    trees = [e for e in effects if e.get("kind") == "worktree"]
    terminals = [e for e in effects if e.get("kind") == "terminal" and e.get("role") == "agent"]
    inputs = [e for e in effects if e.get("kind") == "dispatch_input"]
    if (result.get("state") != "ready" or result.get("stage") != "input_accepted"
            or result.get("turnStart") != "observed" or result.get("keptOpen") is not True
            or _object(result, "mutation").get("replayed") is not False
            or not all(_object(launch, k).get("agent") == agent for k in ("requested", "effective"))
            or len(trees) != 1 or trees[0].get("id") != binding["worktree_id"] or trees[0].get("action") != "reused"
            or len(terminals) != 1 or terminals[0].get("action") != "created"
            or len(inputs) != 1 or inputs[0].get("role") != "agent" or inputs[0].get("state") != "accepted"
            or inputs[0].get("id") != terminals[0].get("id")):
        raise orca.ExecutorError("Orca did not confirm the requested worker launch")
    pins = dict(_ids(result), session_id=terminals[0].get("id"), mode=mode, chat_id=terminals[0].get("sessionId"))
    _check_pins(pins)
    return pins


def start(binding: dict, spec: str) -> dict:
    if orca.in_chat_or_terminal():
        result = start_here(binding, spec)
    else:
        from dkitchen import orca_bridge

        result = orca_bridge.start(binding, spec)
    try:
        pins = receipt(binding, result)
        shown = _show({**binding, **pins}, time.monotonic() + 5, launching=True)
        _active(shown)
    except (ValueError, RecursionError) as exc:
        raise LaunchError(result) from exc
    return dict(pins, process_id=shown["dispatch"]["processIncarnation"])


def _expect(row: dict, **fields) -> None:
    if any(key not in row or row[key] != value for key, value in fields.items()):
        raise orca.ExecutorError("Orca worker moved, changed or is unavailable")


def _show(binding: dict, deadline: float, *, launching: bool = False) -> dict:
    _check_pins(binding)
    dispatch_id, handle = binding["dispatch_id"], binding["session_id"]
    tree, runtime = binding["worktree_id"], binding["runtime_id"]
    shown, _ = orca._metadata("orchestration", "worker-show", "--dispatch", dispatch_id, "--full",
                              runtime_id=runtime, timeout=_remaining(deadline))
    dispatch, worker = _object(shown, "dispatch"), _object(shown, "worker")
    options, observation = _object(worker, "startOptions"), _object(shown, "observation")
    _expect(dispatch, id=dispatch_id, runId=binding["run_id"], taskId=binding["task_id"], assigneeHandle=handle,
            hostScope={"kind": "local", "hostId": "local"}, followedBy=None)
    _expect(worker, dispatchId=dispatch_id, agentTerminalHandle=handle, runtimeEpoch=runtime, worktreeId=tree)
    _expect(options, resolvedWorktreeId=tree, worktree="path:" + binding["cwd"], agent=_provider(binding))
    _expect(_object(options, "mode"), mode=binding["mode"])
    process = dispatch.get("processIncarnation")
    if ("server" in shown or shown.get("handedOnTo") is not None
            or not isinstance(process, str) or not process or (not launching and process != binding.get("process_id"))
            or (binding["mode"] == "structured" and process != f"structured:{binding['chat_id']}")
            or observation.get("status") not in ("live", "exited") or observation.get("exactWorker") is not True):
        raise orca.ExecutorError("Orca worker identity is unavailable")
    _expect(_object(shown, "terminalResource"), ownershipState="owned", ownerDispatchId=dispatch_id,
            worktreeId=tree, terminalHandle=handle, endpointIncarnation=process, endpointId=runtime)
    return shown


def _active(shown: dict) -> None:
    _expect(shown["observation"], status="live")
    _expect(shown["dispatch"], status="dispatched", capabilityRevokedAt=None)
    _expect(shown["worker"], state="ready", stage="input_accepted")


def verify(binding: dict, *, caller: bool = False, timeout: float = 5) -> None:
    deadline = time.monotonic() + timeout
    _active(_show(binding, deadline))
    if not caller:
        return
    handle, chat = os.environ.get("ORCA_TERMINAL_HANDLE"), os.environ.get("ORCA_AGENT_SESSION_ID")
    if (Path.cwd().resolve() != Path(binding["cwd"]) or chat != binding["chat_id"]
            or (handle and handle != binding["session_id"])):
        raise orca.ExecutorError("Run this in the dispatched Orca worker and worktree")
    if binding["mode"] == "structured":
        result, _ = orca._metadata("status", runtime_id=binding["runtime_id"], timeout=_remaining(deadline))
        identity, runtime = _object(result, "caller"), _object(result, "runtime")
        if (identity.get("live") is not True or identity.get("orcaSessionId") != f"orca_session_id:{chat}"
                or runtime.get("reachable") is not True or runtime.get("runtimeId") != binding["runtime_id"]
                or _object(result, "target").get("kind") != "local"):
            raise orca.ExecutorError("The caller is not the dispatched Orca chat")
    elif not handle:
        raise orca.ExecutorError("The caller is not the dispatched Orca terminal")
    else:
        result, _ = orca._metadata("terminal", "show", "--terminal", handle, runtime_id=binding["runtime_id"],
                                   timeout=_remaining(deadline))
        _expect(_object(result, "terminal"), handle=handle, executionHostId="local", worktreeId=binding["worktree_id"])


def completion(pins: dict, messages: list[dict]) -> dict:
    matches = []
    for message in messages:
        if (message.get("type") != "worker_done" or message.get("run_id") != pins["run_id"]
                or message.get("to_handle") != "run:" + pins["run_id"]
                or message.get("from_handle") != pins["session_id"]):
            continue
        payload = message.get("payload")
        if not isinstance(payload, str) or not orca._identifier(message.get("id")):
            raise orca.ExecutorError("Malformed Orca worker_done")
        data = json.loads(payload, object_pairs_hook=orca._unique_fields)
        if isinstance(data, dict) and data.get("dispatchId") == pins["dispatch_id"]:
            _expect(data, taskId=pins["task_id"], outcome="succeeded")
            matches.append(message)
    if len(matches) != 1:
        raise orca.ExecutorError("No unique successful Orca worker_done for this dispatch")
    return matches[0]


def status(binding: dict, *, deadline: float) -> orca.ExecutorStatus:
    shown = _show(binding, deadline)
    dispatch, worker = shown["dispatch"], shown["worker"]
    projection = _object(shown, "projection")
    _expect(projection, dispatchId=binding["dispatch_id"], taskId=binding["task_id"], runId=binding["run_id"])
    state, blocker, reply = "working", "Orca executor still working", None
    if dispatch.get("status") == "dispatched":
        _active(shown)
    else:
        _expect(dispatch, status="completed")
        _expect(worker, stage="settled", state="succeeded")
        _expect(projection, outcome="succeeded")
        # A worker may report success before finishing its last turn.
        activity = _object(projection, "stage").get("activity")
        if activity != "working":
            if shown["observation"]["status"] != "exited":
                _expect(_object(projection, "stage"), activity="done")
                _expect(_object(projection, "evidence"), liveStatus="fresh")
            result, _ = orca._metadata(
                "orchestration", "inbox", "--run", binding["run_id"], "--limit", "1000", "--full",
                runtime_id=binding["runtime_id"], timeout=_remaining(deadline),
            )
            body = completion(binding, orca._rows(result, "messages")).get("body")
            reply = body if isinstance(body, str) else None
            state, blocker = "done", None if binding["released"] else orca.HANDBACK_REQUIRED
    if binding["pending"]:
        blocker = "Orca dispatch pending reconciliation"
    return orca.ExecutorStatus(binding["thread_id"], state, binding["name"], binding["cwd"], reply, blocker,
                               shared_main=binding.get("shared_main") is True)
