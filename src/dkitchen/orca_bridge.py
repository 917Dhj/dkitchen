"""Give a caller outside Orca a one-shot, model-free terminal to own its Run."""
from __future__ import annotations

import fcntl
import json
import os
import shlex
import sys
import time
from contextlib import nullcontext
from pathlib import Path

from dkitchen import ding, orca, orca_mail
from dkitchen.config import state_root


def _receive(path: Path, seconds: int, *, follow_busy: bool = False) -> dict:
    attempt = 0
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=orca._unique_fields)
        except FileNotFoundError:
            time.sleep(0.1)
            continue
        if time.monotonic() >= deadline:
            break
        if not isinstance(data, dict):
            raise orca.ExecutorError("Invalid Orca coordinator receipt")
        if follow_busy and set(data) == {"busy"}:
            # Only fresh progress buys another interval. A crashed terminal leaves a stale counter.
            current = data["busy"]
            if type(current) is not int or current < 1 or current < attempt:
                raise orca.ExecutorError("Invalid Orca wake progress")
            if current > attempt:
                attempt = current
                deadline = time.monotonic() + seconds
            time.sleep(0.1)
            continue
        return data
    raise orca.ExecutorError("Orca coordinator timed out. Inspect the existing dispatch before proceeding")


def start(binding: dict, spec: str) -> dict:
    """Return on worker acceptance. Only the fresh terminal waits for worker_done."""
    keys = ("host", "runtime_id", "worktree_id", "instance_id", "cwd", "name", "executor", "thread_id")
    if binding.get("shared_main") is True:
        keys += ("shared_main",)
    return _handoff({k: binding[k] for k in keys}, spec, None)


def send(binding: dict, message: str, client_id: str, *, wake: bool = False) -> dict:
    """A separate one-shot terminal only sends to the pinned Dispatch."""
    return _handoff(binding, message, orca.executor_path(client_id).stem, wake=wake)


def _handoff(binding: dict, text: str, client_id: str | None, *, wake: bool = False) -> dict:
    try:
        return _request(binding, text, client_id, wake=wake)
    except orca.ExecutorError:
        raise
    except (OSError, ValueError, KeyError, TypeError):
        raise orca.ExecutorError("Orca coordinator outcome unknown") from None


def _ready_terminal(binding: dict, root: Path, cwd: str, thread: str) -> str:
    # Use this installation and the caller's local claim records inside the isolated child.
    command = shlex.join([
        "exec", sys.executable, "-IB", "-c",
        ("import os, sys; sys.path.insert(0, sys.argv[1]); os.environ['XDG_STATE_HOME'] = sys.argv[2]; "
         "from dkitchen.orca_bridge import _run; _run(sys.argv[3])"),
        str(Path(__file__).resolve().parents[1]), str(state_root().parent.resolve()), str(root),
    ])
    result, _ = orca._metadata(
        "terminal", "create", "--worktree", f"path:{cwd}", "--title", f"ding-{thread}",
        "--command", command, runtime_id=binding["runtime_id"], timeout=40,
    )
    terminal = result.get("terminal")
    if (not isinstance(terminal, dict) or terminal.get("executionHostId") != "local"
            or terminal.get("worktreeId") != binding["worktree_id"] or not orca._identifier(terminal.get("handle"))):
        raise orca.ExecutorError("Unexpected Orca coordinator terminal")
    ready = _receive(root / "ready.json", 20)
    if ready != {"handle": terminal["handle"], "cwd": cwd}:
        raise orca.ExecutorError("Orca coordinator identity does not match the created terminal")
    return terminal["handle"]


def _request(binding: dict, text: str, client_id: str | None, *, wake: bool) -> dict:
    thread = orca.executor_path(binding["thread_id"]).stem
    cwd = binding["worktree_id"].partition("::")[2]
    if not cwd.startswith("/") or binding.get("cwd", cwd) != cwd:
        raise orca.ExecutorError("Invalid Orca coordinator worktree")
    root = state_root().resolve() / "orca" / "bridges" / thread
    if client_id:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        root = root / client_id
    try:
        root.mkdir(mode=0o700, parents=True)
    except FileExistsError:
        raise orca.ExecutorError("This Orca coordinator already has a launch intent") from None

    # Only a fresh intent before the first permit write proves no handoff was possible.
    try:
        handle = _ready_terminal(binding, root, cwd, thread)
    except (OSError, ValueError, KeyError, TypeError, RecursionError) as exc:
        if wake and client_id:
            if isinstance(exc, orca.RuntimeChanged):
                raise orca_mail.WakeUnverified(refused=False, reason="runtime_changed") from None
            raise orca.HandoffNotSent("Cannot prepare the Orca wake terminal") from None
        raise
    except Exception as exc:
        if not wake or not client_id:
            raise
        raise orca.HandoffNotSent(orca_mail.report_wake_error(exc)) from None

    # Keep the original admission deadline. A separate lock dies with the waiting process.
    with ding.writer(root / "sender.lock") if wake else nullcontext():
        ding.save_dispatch(root / "permit.json", {
            "binding": binding, "handle": handle, "text": text,
            "client_id": client_id, "expires": time.monotonic() + 20, "wake": wake,
        })
        try:
            receipt = _receive(root / "receipt.json", 60 if client_id else 160, follow_busy=wake)
        finally:
            ding.save_dispatch(root / "permit.json", {"expired": True})
    if wake and client_id and len(receipt) == 1:
        reason, state = next(iter(receipt.items()))
        if reason in orca.WAKE_ALERTS and state in ("refused", "not_sent"):
            raise orca_mail.WakeUnverified(refused=state == "refused", reason=reason)
    if client_id and set(receipt) == {"refused"} and receipt["refused"] in orca.HandoffRefused.CODES:
        raise orca.HandoffRefused(receipt["refused"])
    if wake and client_id and set(receipt) == {"not_sent"} and receipt["not_sent"] is True:
        raise orca.HandoffNotSent("Orca bridge could not verify the handoff target")
    if not client_id and isinstance(receipt.get("unconfirmed"), dict):
        from dkitchen.orca_worker import LaunchError
        raise LaunchError(receipt["unconfirmed"])
    if set(receipt) != {"result"} or not isinstance(receipt["result"], dict):
        raise orca.ExecutorError("Orca coordinator could not confirm the request")
    return receipt["result"]


def _wait(runtime: str, pins: dict) -> dict:
    from dkitchen.orca_worker import completion

    # Only this terminal consumes its own fresh Run. Other coordinators own their own inboxes.
    deadline = time.monotonic() + 24 * 3600
    while time.monotonic() < deadline:
        mail, _ = orca._metadata(
            "orchestration", "check", "--wait", "--timeout-ms", "40000", "--types", "worker_done", "--full",
            runtime_id=runtime, timeout=55,
        )
        if mail.get("runId") != pins["run_id"] or mail.get("cancelled") or mail.get("connectionLost"):
            break
        messages = orca._rows(mail, "messages")
        if not messages and mail.get("timedOut") is True:
            continue
        message = completion(pins, messages)
        return {"run": pins["run_id"], "dispatch": pins["dispatch_id"], "task": pins["task_id"],
                "message": message["id"], "outcome": "succeeded"}
    return {"outcome": "unconfirmed"}


def _wake_permitted(root: Path, permit: dict) -> bool:
    with (root / "sender.lock").open("rb") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return _receive(root / "permit.json", 1) == permit
    return False


def _run(directory: str) -> None:
    from dkitchen.orca_worker import LaunchError, receipt, start_here

    root = Path(directory)
    # Even a replay of the exact terminal command cannot reuse the permit.
    (root / "started").mkdir(mode=0o700)
    handle = os.environ.get("ORCA_TERMINAL_HANDLE")
    if os.environ.get("ORCA_AGENT_SESSION_ID"):
        handle = None
    ding.save_dispatch(root / "ready.json", {"handle": handle, "cwd": str(Path.cwd())})
    if not handle:
        return
    wake_preflight = False
    try:
        permit = _receive(root / "permit.json", 65)
        binding = permit["binding"]
        if permit.get("wake") is True:
            if permit["client_id"] != root.name or binding["thread_id"] != root.parent.name:
                raise orca.ExecutorError("Wrong wake permit")
            wake_preflight = True
        if permit["handle"] != handle:
            raise orca.ExecutorError("Wrong coordinator")
        # send_here checks the live worktree and Worker together after coordinator admission.
        cwd = Path(binding["cwd"]) if wake_preflight else orca._check_worktree(binding)
        if cwd != Path.cwd():
            raise orca.ExecutorError("Wrong coordinator")
        runtime = binding["runtime_id"]
        current, _ = orca._metadata("orchestration", "run-current", "--full", runtime_id=runtime)
        if "run" not in current or current["run"] is not None or time.monotonic() >= permit["expires"]:
            raise orca.ExecutorError("Expected a fresh coordinator")
        if permit["client_id"]:
            attempt = 0

            def permitted() -> bool:
                nonlocal attempt
                if attempt:
                    ding.save_dispatch(root / "receipt.json", {"busy": attempt})
                elif time.monotonic() >= permit["expires"]:
                    return False
                attempt += 1
                return _wake_permitted(root, permit)

            wake_preflight = False
            result = orca_mail.send_here(binding, permit["text"], permit["client_id"],
                                         wake=permit.get("wake") is True, permitted=permitted)
            ding.save_dispatch(root / "receipt.json", {"result": result})
            return
        launch = start_here(binding, permit["text"])
        run = launch.get("run")
        if (not isinstance(run, dict) or run.get("created") is not True
                or not run.get("id") or run["id"] != launch.get("runId")):
            raise orca.ExecutorError("Orca did not create an independent Run")
        pins = receipt(binding, launch)
    except LaunchError as exc:
        pins = exc.pins
        ding.save_dispatch(root / "receipt.json", {"unconfirmed": {
            "runId": pins.get("run_id"), "taskId": pins.get("task_id"), "dispatchId": pins.get("dispatch_id"),
            "mutation": {"requestId": pins.get("request_id")},
        }})
        return
    except orca.HandoffRefused as exc:
        ding.save_dispatch(root / "receipt.json", {"refused": exc.code})
        return
    except orca_mail.WakeUnverified as exc:
        ding.save_dispatch(root / "receipt.json", {exc.reason: "refused" if exc.refused else "not_sent"})
        return
    except orca.HandoffNotSent:
        ding.save_dispatch(root / "receipt.json", {"not_sent": True})
        return
    except (ValueError, OSError, KeyError, TypeError) as exc:
        if wake_preflight and isinstance(exc, orca.RuntimeChanged):
            ding.save_dispatch(root / "receipt.json", {"runtime_changed": "not_sent"})
        else:
            ding.save_dispatch(root / "receipt.json", {"not_sent": True} if wake_preflight else {"result": None})
        return
    ding.save_dispatch(root / "receipt.json", {"result": launch})
    try:
        done = _wait(runtime, pins)
    except (ValueError, OSError, KeyError, TypeError):
        done = {"outcome": "unconfirmed"}
    ding.save_dispatch(root / "done.json", done)
