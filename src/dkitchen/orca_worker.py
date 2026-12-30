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


def _agent_terminal(effects: list[dict]) -> dict:
    terminals = [e for e in effects if e.get("kind") == "terminal" and e.get("role") == "agent"]
    if len(terminals) != 1:
        raise orca.ExecutorError("Expected one Orca worker terminal")
    return terminals[0]


def receipt(binding: dict, result: dict) -> dict:
    """The worker must own a newly created endpoint in the exact reused checkout."""
    launch = _object(result, "launch")
    agent = _provider(binding)
    mode = _object(result, "mode").get("mode")
    effects = orca._rows(result, "effects")
    trees = [e for e in effects if e.get("kind") == "worktree"]
    terminal = _agent_terminal(effects)
    inputs = [e for e in effects if e.get("kind") == "dispatch_input"]
    if (result.get("state") != "ready" or result.get("stage") != "input_accepted"
            or result.get("turnStart") != "observed" or result.get("keptOpen") is not True
            or _object(result, "mutation").get("replayed") is not False
            or not all(_object(launch, k).get("agent") == agent for k in ("requested", "effective"))
            or len(trees) != 1 or trees[0].get("id") != binding["worktree_id"] or trees[0].get("action") != "reused"
            or terminal.get("action") != "created"
            or len(inputs) != 1 or inputs[0].get("role") != "agent" or inputs[0].get("state") != "accepted"
            or inputs[0].get("id") != terminal.get("id")):
        raise orca.ExecutorError("Orca did not confirm the requested worker launch")
    pins = dict(_ids(result), session_id=terminal.get("id"), mode=mode, chat_id=terminal.get("sessionId"))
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
        shown, _ = _show({**binding, **pins}, time.monotonic() + 5, runtime_id=binding["runtime_id"], launching=True)
        _active(shown)
    except (ValueError, RecursionError) as exc:
        raise LaunchError(result) from exc
    return dict(pins, process_id=shown["dispatch"]["processIncarnation"])


def _expect(row: dict, **fields) -> None:
    if any(key not in row or row[key] != value for key, value in fields.items()):
        raise orca.ExecutorError("Orca worker moved, changed or is unavailable")


def _lookup(dispatch_id: str, runtime: str | None, deadline: float) -> tuple[dict, str]:
    return orca._metadata("orchestration", "worker-show", "--dispatch", dispatch_id, "--full",
                          runtime_id=runtime, timeout=_remaining(deadline))


def _check_ownership(binding: dict, shown: dict, owner: dict) -> None:
    worker, projection = shown["worker"], _object(shown, "projection")
    options, resource = worker["startOptions"], shown["terminalResource"]
    agent = _provider(binding)
    _expect(_object(_object(options, "launch"), "effective"), agent=agent)
    if projection.get("provider") is not None:
        _expect(_object(projection, "provider"), id=agent)
    prior = [entry["dispatch_id"] for entry in owner.get("previous_dispatches", [])]
    resource_id = owner.get("resource_id", resource.get("id"))
    if not orca._identifier(resource_id):
        raise orca.ExecutorError("Missing Orca worker terminal resource")
    origin = prior[0] if prior else owner["dispatch_id"]
    _expect(resource, id=resource_id, originDispatchId=origin, priorOwnerDispatchIds=prior,
            releaseState="retained", releaseRequestedAt=None, releaseCompletedAt=None, releaseError=None)
    state = "owned" if binding["dispatch_id"] == owner["dispatch_id"] else "transferred"
    _expect(_object(projection, "resource"), id=resource_id, ownerDispatchId=owner["dispatch_id"],
            state=state, releaseState="retained")
    if "previous_dispatches" not in binding:
        return
    previous = binding["previous_dispatches"][-1]["dispatch_id"]
    _expect(shown["dispatch"], followUpOf=previous)
    # Orca addresses the reused structured Chat as a terminal in follow-up start options.
    _expect(options, worktree="id:" + binding["worktree_id"], terminal=binding["session_id"], agent=None)
    _expect(_object(options, "mode"), mode="terminal")
    terminal = _agent_terminal(orca._rows(worker, "effects"))
    _expect(terminal, action="reused", id=binding["session_id"])
    if "sessionId" in terminal:
        _expect(terminal, sessionId=binding["chat_id"])


def _check_worker(binding: dict, shown: dict, *, launching: bool = False, successor: dict | None = None,
                  historical: bool = False, manual: bool = False) -> None:
    dispatch_id, handle = binding["dispatch_id"], binding["session_id"]
    tree = binding["worktree_id"]
    dispatch, worker = _object(shown, "dispatch"), _object(shown, "worker")
    options, observation = _object(worker, "startOptions"), _object(shown, "observation")
    resource = _object(shown, "terminalResource")
    followed_by = successor["dispatch_id"] if successor else None
    _expect(dispatch, id=dispatch_id, runId=binding["run_id"], taskId=binding["task_id"], assigneeHandle=handle,
            hostScope={"kind": "local", "hostId": "local"}, followedBy=followed_by)
    _expect(worker, dispatchId=dispatch_id, agentTerminalHandle=handle, runtimeEpoch=binding["runtime_id"], worktreeId=tree)
    _expect(options, resolvedWorktreeId=tree)
    if launching or "previous_dispatches" not in binding:
        if dispatch.get("followUpOf") is not None:
            raise orca.ExecutorError("Unexpected Orca worker follow-up")
        _expect(options, worktree="path:" + binding["cwd"], agent=_provider(binding))
        _expect(_object(options, "mode"), mode=binding["mode"])
    process = dispatch.get("processIncarnation")
    observed = observation.get("status") in ("live", "exited") and observation.get("exactWorker") is True
    if ("server" in shown or shown.get("handedOnTo") != followed_by
            or not isinstance(process, str) or not process or (not launching and process != binding.get("process_id"))
            or (binding["mode"] == "structured" and process != f"structured:{binding['chat_id']}")
            or not observed and not (manual and observation.get("status") in ("missing", "unverifiable"))):
        raise orca.ExecutorError("Orca worker identity is unavailable")
    owner = successor or binding
    _expect(resource, ownershipState="owned", ownerDispatchId=owner["dispatch_id"], worktreeId=tree,
            terminalHandle=handle, endpointIncarnation=process, endpointId=owner["runtime_id"])
    if manual or historical or "previous_dispatches" in owner or owner.get("worktree_missing"):
        _check_ownership(binding, shown, owner)


def _show(binding: dict, deadline: float, *, runtime_id: str | None, launching: bool = False) -> tuple[dict, str]:
    _check_pins(binding)
    shown, runtime = _lookup(binding["dispatch_id"], runtime_id, deadline)
    _check_worker(binding, shown, launching=launching, historical=runtime != binding["runtime_id"])
    return shown, runtime


def _check_endpoint_gone(binding: dict, runtime: str, deadline: float) -> None:
    if binding["mode"] == "structured":
        if binding["process_id"] != "structured:" + binding["chat_id"]:
            raise orca.ExecutorError("Orca Chat identity changed")
        command = ("agent", "show", "orca_session_id:" + binding["chat_id"])
    else:
        # A terminal handle from another runtime can be stale while its process still runs.
        if runtime != binding["runtime_id"]:
            raise orca.ExecutorError("Cannot verify a missing terminal across an Orca restart")
        command = ("terminal", "show", "--terminal", binding["session_id"])
    try:
        orca._metadata(*command, runtime_id=runtime, timeout=_remaining(deadline))
    except orca.MissingRecord:
        return
    raise orca.ExecutorError("Orca still knows the original Worker endpoint")


def check_inactive(binding: dict, runtime: str, *, deadline: float) -> None:
    """Manual handback can replace a completion report, never a check for live work."""
    _check_pins(binding)
    try:
        shown, _ = _lookup(binding["dispatch_id"], runtime, deadline)
    except orca.MissingRecord:
        _check_endpoint_gone(binding, runtime, deadline)
        return
    _check_worker(binding, shown, manual=True)
    dispatch, worker = shown["dispatch"], shown["worker"]
    projection = _object(shown, "projection")
    _expect(projection, dispatchId=binding["dispatch_id"], taskId=binding["task_id"], runId=binding["run_id"])
    outcome = {"completed": "succeeded", "failed": "failed"}.get(dispatch.get("status"))
    if not outcome:
        raise orca.ExecutorError("Orca Dispatch is still open")
    _expect(worker, stage="settled", state=outcome)
    _expect(projection, outcome=outcome)
    activity = _object(projection, "stage").get("activity")
    if activity not in ("done", "unknown"):
        raise orca.ExecutorError("Orca Worker may still be working")
    observation = shown["observation"]["status"]
    if observation == "live":
        _expect(_object(projection, "stage"), activity="done")
        _expect(_object(projection, "evidence"), liveStatus="fresh")
    elif observation != "exited":
        if shown["observation"].get("addressable") is True:
            raise orca.ExecutorError("Orca still reports an addressable Worker")
        _check_endpoint_gone(binding, runtime, deadline)


def _active(shown: dict) -> None:
    _expect(shown["observation"], status="live")
    _expect(shown["dispatch"], status="dispatched", capabilityRevokedAt=None)
    _expect(shown["worker"], state="ready", stage="input_accepted")


def verify(binding: dict, *, caller: bool = False, timeout: float = 5) -> None:
    deadline = time.monotonic() + timeout
    shown, _ = _show(binding, deadline, runtime_id=binding["runtime_id"])
    _active(shown)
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


def status(binding: dict, *, deadline: float, runtime_id: str | None = None) -> orca.ExecutorStatus:
    shown, runtime = _show(binding, deadline, runtime_id=runtime_id)
    return _status(binding, shown, runtime, deadline)


def _status(binding: dict, shown: dict, runtime: str, deadline: float) -> orca.ExecutorStatus:
    # The current runtime can read a retained receipt. It never inherits a live Dispatch.
    historical = runtime != binding["runtime_id"]
    if historical and (binding["mode"] != "structured" or binding["pending"]):
        raise orca.ExecutorError("Cannot verify an old Orca Worker on this runtime")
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
                runtime_id=runtime, timeout=_remaining(deadline),
            )
            body = completion(binding, orca._rows(result, "messages")).get("body")
            reply = body if isinstance(body, str) else None
            state, blocker = "done", None if binding["released"] else orca.HANDBACK_REQUIRED
    if historical and state != "done":
        raise orca.ExecutorError("An earlier runtime requires verified Worker completion")
    if binding["pending"]:
        blocker = "Orca dispatch pending reconciliation"
    missing = binding.get("worktree_missing") is True
    if missing and state != "done":
        raise orca.ExecutorError("Missing worktree requires verified Worker completion")
    return orca.ExecutorStatus(binding["thread_id"], state, binding["name"], binding["cwd"], reply, blocker,
                               shared_main=binding.get("shared_main") is True, worktree_missing=missing,
                               receipt_runtime=runtime if historical else None)


def _check_predecessor(binding: dict, shown: dict, owner: dict) -> None:
    _check_worker(binding, shown, successor=owner)
    outcome = {"completed": "succeeded", "failed": "failed"}.get(shown["dispatch"].get("status"))
    if not outcome:
        raise orca.ExecutorError("Orca Worker predecessor has not settled")
    _expect(shown["worker"], state=outcome, stage="settled")
    _expect(shown["projection"], dispatchId=binding["dispatch_id"], taskId=binding["task_id"],
            runId=binding["run_id"], outcome=outcome)


def recover(binding: dict, runtime_id: str, *, deadline: float, worktree_missing: bool = False) -> dict:
    _check_pins(binding)
    if binding["mode"] != "structured" or not orca._identifier(runtime_id):
        raise orca.ExecutorError("Expected a structured Orca Worker")
    old, _ = _lookup(binding["dispatch_id"], runtime_id, deadline)
    dispatch = _object(old, "dispatch")
    _expect(dispatch, id=binding["dispatch_id"], taskId=binding["task_id"], runId=binding["run_id"])
    latest = dispatch.get("followedBy")
    if latest is None and old.get("handedOnTo") is None:
        _check_worker(binding, old, historical=True)
        if dispatch.get("status") == "failed":
            raise orca.ExecutorError(
                "No Orca follow-up. If the assignment is unfinished, continue it in the same Worker Chat "
                f"in Orca, then run ding recover {binding['ticket']} again")
        raise orca.ExecutorError(f"No Orca follow-up. Check ding status --issue {binding['ticket']} before handback")

    # followedBy points to the current owner. Each followUpOf must point to the immediate predecessor.
    resource = _object(old, "terminalResource")
    prior = resource.get("priorOwnerDispatchIds")
    history = [*binding.get("previous_dispatches", []), {key: binding[key] for key in orca.ROUTE_FIELDS}]
    if (not isinstance(prior, list) or prior[:len(history)] != [row["dispatch_id"] for row in history]
            or not all(orca._identifier(key) for key in [*prior, latest])
            or len(set(prior + [latest])) != len(prior) + 1):
        raise orca.ExecutorError("Invalid Orca Worker ownership history")
    _expect(old, handedOnTo=latest)
    _expect(resource, ownerDispatchId=latest, releaseState="retained")
    resource_id = binding.get("resource_id", resource.get("id"))
    tasks = {entry["task_id"] for entry in history}
    predecessors = [(binding, old)]
    for key in prior[len(history):] + [latest]:
        shown, _ = _lookup(key, runtime_id, deadline)
        route = {"dispatch_id": key, "task_id": _object(shown, "dispatch").get("taskId"),
                 "runtime_id": _object(shown, "worker").get("runtimeEpoch")}
        if not all(orca._identifier(value) for value in route.values()) or route["task_id"] in tasks:
            raise orca.ExecutorError("Invalid or repeated Orca Worker route")
        tasks.add(route["task_id"])
        candidate = dict(binding, **route, resource_id=resource_id, previous_dispatches=history)
        if key != latest:
            predecessors.append((candidate, shown))
            history = [*history, route]
    if worktree_missing:
        candidate["worktree_missing"] = True
    for previous, receipt in predecessors:
        _check_predecessor(previous, receipt, candidate)
    _check_worker(candidate, shown)
    current = _status(candidate, shown, runtime_id, deadline)
    if shown["dispatch"]["status"] != "dispatched" and current.state != "done":
        raise orca.ExecutorError("Orca worker follow-up has not finished its last turn")
    return candidate
