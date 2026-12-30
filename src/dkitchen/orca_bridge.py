"""Give a caller outside Orca a one-shot, model-free terminal to own its Run."""
from __future__ import annotations

import json
import os
import shlex
import sys
import time
from pathlib import Path

from dkitchen import ding, orca
from dkitchen.config import state_root


def _receive(path: Path, seconds: int) -> dict:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=orca._unique_fields)
        except FileNotFoundError:
            time.sleep(0.1)
            continue
        if not isinstance(data, dict):
            raise orca.ExecutorError("Invalid Orca coordinator receipt")
        return data
    raise orca.ExecutorError("Orca coordinator timed out. Inspect the existing dispatch before proceeding")


def start(binding: dict, spec: str) -> dict:
    """Return on worker acceptance. Only the fresh terminal waits for worker_done."""
    keys = ("host", "runtime_id", "worktree_id", "instance_id", "cwd", "name", "executor", "thread_id")
    if binding.get("shared_main") is True:
        keys += ("shared_main",)
    return _handoff({k: binding[k] for k in keys}, spec, None)


def send(binding: dict, message: str, client_id: str) -> dict:
    """A separate one-shot terminal only sends to the pinned Dispatch."""
    return _handoff(binding, message, orca.executor_path(client_id).stem)


def _handoff(binding: dict, text: str, client_id: str | None) -> dict:
    try:
        return _request(binding, text, client_id)
    except orca.ExecutorError:
        raise
    except (OSError, ValueError, KeyError, TypeError):
        raise orca.ExecutorError("Orca coordinator outcome unknown") from None


def _request(binding: dict, text: str, client_id: str | None) -> dict:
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

    # Import this installation, even if the checkout contains a package with our name.
    command = shlex.join([
        "exec", sys.executable, "-IB", "-c",
        "import sys; sys.path.insert(0, sys.argv[1]); from dkitchen.orca_bridge import _run; _run(sys.argv[2])",
        str(Path(__file__).resolve().parents[1]), str(root),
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

    ding.save_dispatch(root / "permit.json", {
        "binding": binding, "handle": terminal["handle"], "text": text,
        "client_id": client_id, "expires": time.monotonic() + 20,
    })
    try:
        receipt = _receive(root / "receipt.json", 60 if client_id else 160)
    finally:
        ding.save_dispatch(root / "permit.json", {"expired": True})
    if client_id and receipt == {"refused": True}:
        raise orca.HandoffRefused("Orca refused the handoff. Nothing was delivered.")
    if not client_id and isinstance(receipt.get("unconfirmed"), dict):
        from dkitchen.orca_worker import LaunchError
        raise LaunchError(receipt["unconfirmed"])
    if not isinstance(receipt.get("result"), dict):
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
    try:
        permit = _receive(root / "permit.json", 65)
        binding = permit["binding"]
        if permit["handle"] != handle or orca._check_worktree(binding) != Path.cwd():
            raise orca.ExecutorError("Wrong coordinator")
        runtime = binding["runtime_id"]
        current, _ = orca._metadata("orchestration", "run-current", "--full", runtime_id=runtime)
        if "run" not in current or current["run"] is not None or time.monotonic() >= permit["expires"]:
            raise orca.ExecutorError("Expected a fresh coordinator")
        if permit["client_id"]:
            from dkitchen.orca_mail import send_here

            result = send_here(binding, permit["text"], permit["client_id"])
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
    except orca.HandoffRefused:
        ding.save_dispatch(root / "receipt.json", {"refused": True})
        return
    except (ValueError, OSError, KeyError, TypeError):
        ding.save_dispatch(root / "receipt.json", {"result": None})
        return
    ding.save_dispatch(root / "receipt.json", {"result": launch})
    try:
        done = _wait(runtime, pins)
    except (ValueError, OSError, KeyError, TypeError):
        done = {"outcome": "unconfirmed"}
    ding.save_dispatch(root / "done.json", done)
