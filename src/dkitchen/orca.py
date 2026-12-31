"""Identity and local delivery for Orca Bot roles and ticket executors."""
from __future__ import annotations

import errno
import json
import os
import re
import socket
import subprocess
import time
from collections.abc import Iterator, Mapping
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID, uuid4

PREFIX = "orca-bot:"
CHAT_PREFIX = "orca-chat:"
HANDBACK_REQUIRED = "Orca executor not released"
WAKE_ALERTS = frozenset({"probe_exhausted", "runtime_changed"})
_SESSION_ID = "ORCA_AGENT_SESSION_ID"
_CLI_TIMEOUT = 5
_EXECUTOR_TIMEOUT = 3
_PROBE_COMMANDS = (("worktree", "show"), ("orchestration", "worker-show"))
_TRANSIENT_PROBE_CODES = (
    "runtime_unavailable", "runtime_timeout", "runtime_disconnected",
    "runtime_connection_failed", "runtime_rpc_queue_overloaded",
)
RECOVERY_FIELDS = ("previous_dispatches", "resource_id")
ROUTE_FIELDS = ("runtime_id", "task_id", "dispatch_id")
WORKER_FIELDS = ("executor", "cwd", "name", "run_id", "task_id", "dispatch_id", "mode", "chat_id",
                 "process_id", "request_id")
EXECUTOR_FIELDS = ("host", "runtime_id", "worktree_id", "instance_id", "session_id", "repo", "ticket", "thread_id")


@dataclass(frozen=True)
class Binding:
    host: str
    bot_id: str
    chat_id: str


def local_host() -> str:
    """Bind the local queue to the OS hostname across Orca runtime restarts."""
    import hashlib
    try:
        hostname = socket.gethostname()
    except OSError:
        raise ValueError("Cannot identify the local host") from None
    return hashlib.sha256(hostname.encode()).hexdigest()


def in_orca(environ: Mapping[str, str] | None = None) -> bool:
    env = os.environ if environ is None else environ
    return bool(env.get(_SESSION_ID, "").strip() or env.get("ORCA_STRUCTURED_SESSION"))


def in_chat_or_terminal() -> bool:
    """A hint about the caller's environment, never proof of a Bot identity."""
    return in_orca() or bool(os.environ.get("ORCA_TERMINAL_HANDLE"))


def _command_error(action: tuple[str, ...], output: bytes | None, runtime_id: str | None) -> ValueError:
    """Only a structured failure can establish a retryable read or a refused write."""
    unknown = ValueError("Local Orca command failed")
    if not output:
        return unknown
    try:
        failure = json.loads(output, object_pairs_hook=_unique_fields)
        reported = failure["_meta"]["runtimeId"]
        if (action == ("orchestration", "worker-start") and reported == runtime_id
                and isinstance(failure.get("result"), dict)):
            from dkitchen.orca_worker import LaunchError
            return LaunchError(failure["result"])
        error = failure["error"]
        if failure["ok"] is not False or "result" in failure or not isinstance(error["code"], str):
            return unknown
        if (action == ("orchestration", "send") and runtime_id and reported == runtime_id
                and error["code"] in HandoffRefused.CODES and error["data"]["effectsApplied"] is False):
            return HandoffRefused(error["code"], hold=error["data"].get("hold"))
        if action in _PROBE_COMMANDS or action in (("terminal", "create"), ("orchestration", "run-current")):
            if reported is not None:
                if not _identifier(reported):
                    return unknown
                if runtime_id is not None and reported != runtime_id:
                    return RuntimeChanged()
            if action in _PROBE_COMMANDS and error["code"] in _TRANSIENT_PROBE_CODES:
                return ProbeUnavailable("Local Orca identity check unavailable")
    except (KeyError, TypeError, ValueError, RecursionError):
        pass
    return unknown


def _metadata(*command: str, runtime_id: str | None = None, timeout: float = _CLI_TIMEOUT,
              input_text: str | None = None) -> tuple[dict, str]:
    try:
        process = subprocess.run(
            ["orca", *command, "--environment", "local", "--json"],
            **({"stdin": subprocess.DEVNULL} if input_text is None else {"input": input_text.encode()}),
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=timeout, check=True,
        )
    except subprocess.CalledProcessError as exc:
        raise _command_error(command[:2], exc.stdout, runtime_id) from None
    except (OSError, subprocess.SubprocessError) as exc:
        # A timeout on a mutating command can hide a successful submission.
        if (command[:2] in _PROBE_COMMANDS
                and (isinstance(exc, subprocess.TimeoutExpired) or isinstance(exc, OSError) and transient_io(exc))):
            raise ProbeUnavailable("Local Orca identity check unavailable") from None
        raise ValueError("Local Orca CLI is unavailable") from None
    try:
        response = json.loads(process.stdout, object_pairs_hook=_unique_fields)
    except ValueError:
        raise ValueError("Orca CLI returned incompatible metadata") from None
    if not isinstance(response, dict) or response.get("ok") is not True or "error" in response:
        raise ValueError("Local Orca could not verify metadata")
    result = response.get("result")
    meta = response.get("_meta")
    reported_id = meta.get("runtimeId") if isinstance(meta, dict) else None
    if not isinstance(result, dict) or not isinstance(reported_id, str) or not reported_id:
        raise ValueError("Orca CLI returned incompatible metadata")
    if runtime_id is not None and reported_id != runtime_id:
        raise RuntimeChanged()
    return result, reported_id


def _rows(result: dict, key: str) -> list[dict]:
    rows = result.get(key)
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError("Orca CLI returned incompatible metadata")
    return rows


@dataclass(frozen=True)
class ExecutorStatus:
    thread_id: str
    state: str
    name: str
    cwd: str
    reply: str | None
    blocker: str | None
    shared_main: bool = False
    worktree_missing: bool = False
    receipt_runtime: str | None = None
    failed_receipt: str | None = None


class ExecutorError(ValueError):
    """Expose only receipt identifiers, never the CLI's echoed command or message."""

    def __init__(self, message: str, *, request_id: str | None = None, message_id: str | None = None):
        super().__init__(message)
        self.request_id = request_id
        self.message_id = message_id


class ProbeUnavailable(ExecutorError):
    """A read-only Worker check encountered a temporary transport or I/O error."""


class RuntimeChanged(ExecutorError):
    """Orca reported a different runtime from the one that owns the Dispatch."""

    def __init__(self):
        super().__init__("Orca runtime changed during verification")


def transient_io(exc: OSError) -> bool:
    return isinstance(exc, (TimeoutError, InterruptedError, BlockingIOError, ConnectionError)) or exc.errno in (
        errno.EAGAIN, errno.EBUSY, errno.EIO, errno.ESTALE, errno.ETIMEDOUT, errno.EMFILE, errno.ENFILE,
    )


class HandoffNotSent(ExecutorError):
    """A preflight check failed before submitting the handoff."""


class HandoffRefused(ExecutorError):
    """The original runtime confirmed the handoff had no effects."""

    CODES = ("recipient_busy", "recipient_unreachable")

    def __init__(self, code: str, *, hold: str | None = None):
        self.code = code if code in self.CODES else "refused"
        # A prompt, failed turn or detached chat also reports recipient_busy.
        self.transient = self.code == "recipient_busy" and hold == "busy"
        super().__init__(f"Orca refused the handoff ({self.code}). Nothing was delivered.")


def _executor_directory() -> Path:
    from dkitchen.config import state_root

    return state_root() / "orca" / "executors"


def executor_path(thread_id: str) -> Path:
    if not isinstance(thread_id, str) or str(UUID(thread_id)) != thread_id:
        raise ValueError("Expected a canonical executor ID")
    return _executor_directory() / f"{thread_id}.json"


def _unique_fields(pairs: list[tuple]) -> dict:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate Orca binding field")
    return fields


def _executor_record(path: Path, *, probe: bool = False) -> dict | None:
    from dkitchen.ding import ISSUE_REPOSITORY

    try:
        if path != executor_path(path.stem) or path.is_symlink() or not path.is_file():
            return None
        record = json.loads(path.read_bytes(), object_pairs_hook=_unique_fields)
    except (OSError, ValueError, RecursionError) as exc:
        if probe and isinstance(exc, OSError):
            if transient_io(exc):
                raise ProbeUnavailable("Cannot read the Orca executor binding") from None
            raise ExecutorError("Cannot verify the Orca executor binding") from None
        return None
    if (isinstance(record, dict) and record.get("thread_id") == path.stem
            and isinstance(record.get("repo"), str) and re.fullmatch(ISSUE_REPOSITORY, record["repo"])
            and type(record.get("ticket")) is int and record["ticket"] > 0):
        return record
    return None


def executor_paths() -> list[Path]:
    return sorted(_executor_directory().glob("*.json"))


def _executor_records(*, probe: bool = False) -> Iterator[dict]:
    for path in executor_paths():
        if record := _executor_record(path, probe=probe):
            yield record


def protects_copy(path: Path, *, dispatch: dict | None = None,
                  released: tuple[str, int, str] | None = None) -> bool:
    """Protect reserved paths from copy cleanup and incompatible dispatches."""
    target = path.resolve()
    sharing = dispatch is not None and dispatch.get("shared_main") is True
    # The intent owns a worktree before a worker can claim it.
    intents = (_executor_directory().parent / "dispatch").glob("*/*/*.json")
    for binding in [*executor_paths(), *intents]:
        try:
            row = json.loads(binding.read_bytes(), object_pairs_hook=_unique_fields)
        except (OSError, ValueError, RecursionError):
            return True
        if not isinstance(row, dict):
            return True
        worktree = row.get("worktree_id") if row else None
        cwd = worktree.partition("::")[2] if isinstance(worktree, str) else ""
        if not cwd.startswith("/") or "\0" in cwd:
            return True
        root = Path(cwd).resolve()
        shared = row.get("shared_main") is True and row.get("cwd") == cwd
        if root == target:
            # Only a post-close hint can exclude the released owner's own two records.
            if (released and not shared and cwd == str(target)
                    and (row.get("repo"), row.get("ticket"), row.get("thread_id")) == released):
                from dkitchen.ding import dispatch_path
                repo, number, thread = released
                if (binding == executor_path(thread) and row.get("released") is True and row.get("pending") is False
                        or binding == dispatch_path(repo, number) and row.get("phase") == "claimed"):
                    continue
            # A new ticket can use the same main checkout after an Orca
            # restart. Each Worker still verifies its own runtime on use.
            if sharing and shared and all(row.get(k) == dispatch[k] for k in ("host", "worktree_id", "instance_id")):
                continue
            return True
        # A shared main doesn't reserve nested worktrees. Cleanup still
        # protects main and every directory that contains it.
        if (not sharing and root.is_relative_to(target)) or (not shared and target.is_relative_to(root)):
            return True
    return False


def executor_keys() -> Iterator[tuple[str, int, str]]:
    for row in _executor_records():
        yield row["repo"], row["ticket"], row["thread_id"]


def _identifier(value) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", value))


def _conflicting_chat(binding: dict, thread_id: str, *, probe: bool = False) -> bool:
    return any(other["thread_id"] != thread_id and all(
        other.get(key) == binding[key] for key in ("host", "runtime_id", "session_id")
    ) for other in _executor_records(probe=probe))


def conflicting_worker(binding: dict, *, probe: bool = False) -> bool:
    return any(other["thread_id"] != binding["thread_id"] and other.get("host") == binding["host"]
               and (other.get("session_id") == binding["session_id"]
                    or binding["chat_id"] is not None and other.get("chat_id") == binding["chat_id"])
               for other in _executor_records(probe=probe))


def executor_worktree(cwd: Path, *, shared_main: bool = False, timeout: float = _CLI_TIMEOUT,
                      runtime_id: str | None = None) -> dict:
    """Require the exact local Git worktree, regardless of which tool created it."""
    try:
        path = str(cwd.resolve(strict=True))
        result, runtime = _metadata("worktree", "show", "--worktree", f"path:{path}",
                                    timeout=timeout, runtime_id=runtime_id)
    except (ProbeUnavailable, RuntimeChanged):
        raise
    except (OSError, ValueError, RecursionError) as exc:
        if isinstance(exc, OSError) and transient_io(exc):
            raise ProbeUnavailable("Cannot read the local Orca worktree") from None
        raise ExecutorError("Cannot verify a unique local Orca worktree") from None
    tree = result.get("worktree")
    if (not isinstance(tree, dict) or "server" in tree or tree.get("hostId") != "local"
            or type(shared_main) is not bool or tree.get("isMainWorktree") is not shared_main
            or tree.get("isBare") is not False
            or tree.get("isArchived") is not False or not _identifier(tree.get("repoId"))
            or tree.get("path") != path or tree.get("id") != f"{tree['repoId']}::{path}"
            or not _identifier(tree.get("instanceId"))):
        raise ExecutorError("Expected the matching local Orca Git checkout")
    pins = {"host": local_host(), "runtime_id": runtime, "worktree_id": tree["id"], "instance_id": tree["instanceId"]}
    if shared_main:
        pins["shared_main"] = True
    return pins


def _worktree_runtime(binding: dict, *, timeout: float = _CLI_TIMEOUT, require_current: bool = True) -> str:
    if binding.get("worktree_missing"):
        raise ExecutorError("A Worker recovered without its worktree is read-only")
    tree = binding.get("worktree_id")
    if (binding.get("host") != local_host() or not isinstance(tree, str)
            or not tree.partition("::")[2].startswith("/") or not _identifier(binding.get("instance_id"))):
        raise ExecutorError("Invalid local Orca executor worktree binding")
    path = Path(tree.partition("::")[2])
    current = executor_worktree(path, shared_main=binding.get("shared_main", False), timeout=timeout,
                               runtime_id=binding["runtime_id"] if require_current else None)
    runtime = current.pop("runtime_id")
    if require_current and runtime != binding["runtime_id"]:
        raise RuntimeChanged()
    if any(binding.get(key) != value for key, value in current.items()):
        raise ExecutorError("Orca executor worktree changed")
    return runtime


def _check_worktree(binding: dict, *, timeout: float = _CLI_TIMEOUT) -> Path:
    _worktree_runtime(binding, timeout=timeout)
    return Path(binding["worktree_id"].partition("::")[2])


def worker_worktree_missing(binding: dict) -> bool:
    from dkitchen import copies

    path = Path(binding["cwd"])
    try:
        path.lstat()
    except FileNotFoundError:
        if (binding.get("shared_main") or binding["pending"] or not _identifier(binding["instance_id"])
                or not path.is_absolute() or path.parent.resolve(strict=True) != path.parent
                or str(path) != binding["worktree_id"].partition("::")[2]):
            raise ExecutorError("Cannot verify the missing linked worktree") from None
        records = [entry for entry in copies.entries() if entry["path"] == str(path)]
        if (len(records) != 1 or records[0]["kind"] != "worktree"
                or records[0]["ticket"] != f"{binding['repo']}#{binding['ticket']}"
                or records[0].get("recorded_by") != binding["thread_id"]):
            raise ExecutorError("Missing or conflicting ticket worktree registration") from None
        return True
    if binding.get("worktree_missing") or path.is_symlink():
        raise ExecutorError("The original Orca Worker path has been replaced")
    return False


def _chat_place(binding: dict, deadline: float) -> dict:
    session = binding.get("session_id")
    if not _identifier(session) or binding.get("host") != local_host():
        raise ExecutorError("Invalid local Orca executor session")
    try:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ValueError
        result, _ = _metadata("agent", "show", session, runtime_id=binding["runtime_id"], timeout=remaining)
        places = _rows(result, "places")
    except (OSError, ValueError, RecursionError):
        raise ExecutorError("Local Orca chat unavailable or runtime changed") from None
    if "server" in result or result.get("kind") != "chat" or result.get("orcaSessionId") != session:
        raise ExecutorError("Orca chat missing, changed or ambiguous")
    if len(places) != 1:
        raise ExecutorError("Orca chat missing, changed or ambiguous")
    place = places[0]
    # A cleared chat can keep its root ID while the active pane moves to a different session.
    pane = place.get("paneKey")
    if pane is not None and (not isinstance(pane, str) or pane.partition(":")[0] != f"structured-agent-session-{session}"):
        raise ExecutorError("Orca chat session changed")
    if ("server" in place or place.get("kind") != "chat" or place.get("agent") != "codex" or place.get("hostId") != "local"
            or place.get("orcaSessionId") != session or place.get("worktreeId") != binding["worktree_id"]
            or place.get("state") not in ("working", "done")
            or place["state"] == "done" and place.get("mainAgentState", "done") != "done"):
        raise ExecutorError("Orca chat identity changed")
    return place


def valid_executor_fields(row: dict) -> bool:
    worker = "dispatch_id" in row
    fields = {*EXECUTOR_FIELDS, "released", "pending"}
    if worker:
        fields.update(WORKER_FIELDS)
        if "lost_jobs" in row:
            jobs = row["lost_jobs"]
            if (row.get("released") is not True or row.get("pending") is not False
                    or not isinstance(jobs, list) or not jobs
                    or any(not isinstance(job, dict) or set(job) != {"run_id", "timestamp_ns", "reason"}
                           or not _request_id(job["run_id"]) or type(job["timestamp_ns"]) is not int
                           or job["timestamp_ns"] <= 0 or not isinstance(job["reason"], str)
                           or not job["reason"].strip() for job in jobs)
                    or len({job["run_id"] for job in jobs}) != len(jobs)):
                return False
            fields.add("lost_jobs")
        if "failed_receipt" in row:
            if not _identifier(row["failed_receipt"]) or row.get("released") is not True or row.get("pending") is not False:
                return False
            fields.add("failed_receipt")
        if "previous_dispatches" in row:
            fields.update(RECOVERY_FIELDS)
        if row.get("shared_main") is True:
            fields.add("shared_main")
        elif row.get("worktree_missing") is True:
            fields.add("worktree_missing")
    elif "instance_id" not in row:
        fields.remove("instance_id")
    return (set(row) == fields
            and all(isinstance(row[k], str) and row[k].strip()
                    for k in ("host", "runtime_id", "session_id", "worktree_id"))
            and isinstance(row["released"], bool) and isinstance(row["pending"], bool))


def executor_status(repo: str, number: int, thread_id: str, *, deadline: float | None = None,
                    probe: bool = False, require_current: bool = False) -> ExecutorStatus:
    """Only the pinned local executor can establish that a released ticket has finished."""
    def unknown(reason: str) -> ExecutorStatus:
        return ExecutorStatus(thread_id, "unknown", "Orca executor", "", None, f"Orca executor unknown: {reason}")

    end = time.monotonic() + _EXECUTOR_TIMEOUT
    if deadline is not None:
        end = min(end, deadline)
    try:
        path = executor_path(thread_id)
    except ValueError:
        return unknown("invalid executor ID")
    row = _executor_record(path, probe=probe)
    if not row or (row["repo"], row["ticket"]) != (repo, number):
        return unknown("missing or mismatched local binding")
    if not valid_executor_fields(row):
        return unknown("invalid local binding")
    worker = "dispatch_id" in row
    session = row["session_id"]
    workspace, _, cwd = row["worktree_id"].partition("::")
    if not workspace or not cwd.startswith("/") or "\0" in cwd or not _identifier(session):
        return unknown("invalid worktree or chat ID")
    try:
        if row["host"] != local_host():
            return unknown("binding belongs to another host")
        if _conflicting_chat(row, thread_id, probe=probe):
            return unknown("conflicting chat bindings")
        remaining = end - time.monotonic()
        if remaining <= 0:
            if probe and worker:
                raise ProbeUnavailable("Orca Worker status check timed out")
            return unknown("status deadline exceeded")
        if worker:
            from dkitchen import orca_worker
            missing = worker_worktree_missing(row)
            if missing:
                _, runtime = local_status(timeout=remaining)
                if require_current and runtime != row["runtime_id"]:
                    raise RuntimeChanged()
            else:
                runtime = _worktree_runtime(row, timeout=remaining, require_current=require_current)
            if missing or runtime != row["runtime_id"] or "previous_dispatches" in row:
                from dkitchen.ding import dispatch_record, same_executor
                if conflicting_worker(row, probe=probe):
                    return unknown("conflicting Worker bindings")
                intent = dispatch_record(repo, number)
                if not intent or intent["phase"] != "claimed" or not same_executor(intent, row):
                    return unknown("Worker no longer matches the ticket")
            if row["cwd"] != cwd:
                return unknown("worker worktree changed")
            proof = dict(row, worktree_missing=True) if missing else row
            status = orca_worker.status(proof, deadline=end, runtime_id=runtime)
            if missing:
                worker_worktree_missing(proof)
            return status if _executor_record(path, probe=probe) == row else unknown("binding changed during status check")
        if "instance_id" in row:
            _check_worktree(row, timeout=remaining)
        place = _chat_place(row, end)
    except (OSError, ValueError, RecursionError, KeyError, TypeError) as exc:
        if worker:
            if require_current and isinstance(exc, RuntimeChanged):
                raise
            if probe and (isinstance(exc, ProbeUnavailable) or isinstance(exc, OSError) and transient_io(exc)):
                raise ProbeUnavailable("Cannot read the Orca Worker identity") from None
            reason = "cannot verify local Worker, worktree or completion"
            if row["mode"] == "structured" and not row["pending"] and not row["released"]:
                reason += f". To check for a follow-up, run ding recover {number}"
            return unknown(reason)
        return unknown("local chat unavailable or runtime changed")
    if _executor_record(path, probe=probe) != row:
        return unknown("binding changed during status check")
    state = place["state"]
    name, reply = place.get("title"), place.get("lastAssistantMessage")
    blocker = None
    if row["pending"]:
        blocker = "Orca dispatch pending reconciliation"
    elif state == "working":
        blocker = "Orca executor still working"
    elif not row["released"]:
        blocker = HANDBACK_REQUIRED
    return ExecutorStatus(thread_id, state, name if isinstance(name, str) and name else "Orca executor",
                          cwd, reply if isinstance(reply, str) else None, blocker)


def _request_id(value) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", value))


def verify_executor(binding: dict, *, caller: bool = False) -> None:
    cwd = _check_worktree(binding)
    if "dispatch_id" in binding:
        from dkitchen import orca_worker
        if binding.get("cwd") != str(cwd) or (caller and Path.cwd().resolve() != cwd):
            raise ExecutorError("Run this in the dispatched Orca Worker worktree")
        orca_worker.verify(binding, caller=caller)
        return
    _chat_place(binding, time.monotonic() + _EXECUTOR_TIMEOUT)
    if not caller:
        return
    session = binding["session_id"]
    if os.environ.get(_SESSION_ID) != session or Path.cwd().resolve() != cwd:
        raise ExecutorError("Run this in the dispatched Orca executor chat and worktree")
    try:
        status, runtime = _metadata("status", runtime_id=binding["runtime_id"])
        bots, _ = _metadata("bot", "list", runtime_id=runtime)
        bot_rows = _rows(bots, "bots")
    except (OSError, ValueError, RecursionError):
        raise ExecutorError("Cannot verify the local Orca caller") from None
    identity = status.get("caller")
    host = status.get("runtime")
    if (not isinstance(identity, dict) or identity.get("live") is not True
            or identity.get("orcaSessionId") != f"orca_session_id:{session}"
            or not isinstance(host, dict) or host.get("reachable") is not True or host.get("runtimeId") != runtime
            or not isinstance(status.get("target"), dict) or status["target"].get("kind") != "local"
            or any(bot.get("self") for bot in bot_rows)):
        raise ExecutorError("The caller is not the dispatched Orca executor")


def executor_binding(repo: str, number: int, thread_id: str, binding: dict) -> dict:
    executor_path(thread_id)
    worker = "dispatch_id" in binding
    if not worker and os.environ.get("CODEX_THREAD_ID") != thread_id:
        raise ExecutorError("Mismatched Orca executor thread")
    verify_executor(binding, caller=True)
    if _conflicting_chat(binding, thread_id):
        raise ExecutorError("Conflicting Orca executor bindings")
    pins = {k: binding[k] for k in ("host", "runtime_id", "worktree_id", "instance_id", "session_id")}
    if worker:
        pins.update({k: binding[k] for k in WORKER_FIELDS})
        if "previous_dispatches" in binding:
            pins.update({k: binding[k] for k in RECOVERY_FIELDS})
        if binding.get("shared_main") is True:
            pins["shared_main"] = True
    return dict(pins, repo=repo, ticket=number, thread_id=thread_id, released=False, pending=False)


def current_worker() -> dict | None:
    chat, terminal = os.environ.get(_SESSION_ID), os.environ.get("ORCA_TERMINAL_HANDLE")
    if not chat and not terminal:
        return None
    matches = [row for row in _executor_records() if "dispatch_id" in row and (
        chat and row.get("chat_id") == chat or terminal and row.get("session_id") == terminal)]
    if len(matches) > 1:
        raise ExecutorError("Ambiguous Orca Worker identity")
    return matches[0] if matches else None


def verified_claim(thread_id: str, *, require_current: bool = False) -> tuple[dict, ExecutorStatus]:
    path = executor_path(thread_id)
    row = _executor_record(path, probe=True)
    if (row and _identifier(row.get("instance_id")) and row.get("released") is False
            and row.get("pending") is False):
        status = executor_status(row["repo"], row["ticket"], thread_id, probe=True, require_current=require_current)
        if status.state != "unknown" and _executor_record(path, probe=True) == row:
            return row, status
    raise ExecutorError("Orca executor is read-only: missing, changed, pending or released binding")


def executor_address(thread_id: str) -> dict:
    # A newer runtime can prove completion for handback, but cannot receive the old Worker's mail.
    row, status = verified_claim(thread_id, require_current=True)
    if status.state == "failed":
        raise ExecutorError("Failed Orca Worker is read-only. Check ding status before handback")
    if status.worktree_missing:
        raise ExecutorError("An Orca Worker without its worktree is read-only")
    if status.receipt_runtime:
        raise ExecutorError("A completed Worker from an earlier Orca runtime is read-only")
    return row


def _executor_call(binding: dict, action: str, *args: str) -> dict:
    if action not in ("send", "wait") or "dispatch_id" in binding:
        raise ExecutorError("Only existing Orca Chats support agent send and wait")
    if action == "send":
        thread = binding.get("thread_id")
        if not _request_id(thread) or executor_address(thread) != binding:
            raise ExecutorError("Orca send requires the original claimed Chat binding")
        args = (binding["session_id"], *args)
    try:
        proc = subprocess.run(
            ["orca", "agent", action, *args, "--environment", "local", "--json"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=_CLI_TIMEOUT, check=False,
        )
        reply = json.loads(proc.stdout, object_pairs_hook=_unique_fields)
    except (OSError, subprocess.SubprocessError, ValueError, RecursionError):
        raise ExecutorError(f"Orca {action} receipt unavailable") from None
    if not isinstance(reply, dict):
        raise ExecutorError(f"Invalid Orca {action} receipt")
    meta = reply.get("_meta")
    runtime = meta.get("runtimeId") if isinstance(meta, dict) else None
    if runtime is not None and runtime != binding["runtime_id"]:
        raise ExecutorError("Orca runtime changed")
    error = reply.get("error")
    if reply.get("ok") is False and isinstance(error, dict) and isinstance(error.get("data"), dict):
        data = error["data"]
        request = data.get("orchestrationRequestId", data.get("requestId"))
        if action == "send" and _request_id(request):
            raise ExecutorError("Orca send outcome unknown", request_id=request)
    result = reply.get("result")
    if (reply.get("ok") is not True or runtime != binding["runtime_id"] or not isinstance(result, dict)
            or "server" in result or "error" in reply):
        raise ExecutorError(f"Orca {action} receipt unavailable")
    expected = 0
    if action == "wait" and result.get("status") != "done":
        expected = 2 if result.get("status") == "timed_out" else 1
    if proc.returncode != expected:
        raise ExecutorError(f"Orca {action} receipt unavailable")
    return result


def send_executor(binding: dict, message: str) -> dict:
    """Only a previously claimed Chat can still receive agent messages."""
    text = [f"--text={message}"] if message.startswith("-") else ["--text", message]
    result = _executor_call(binding, "send", *text)
    session = binding["session_id"]
    receipt = result.get("receipt")
    if result.get("status") != "accepted" or not isinstance(receipt, dict):
        raise ExecutorError("Orca did not confirm the send")
    chat, request = receipt.get("chat"), receipt.get("requestId")
    if (type(receipt.get("v")) is not int or receipt["v"] != 1 or receipt.get("kind") != "chat" or not _request_id(request)
            or receipt.get("orcaSessionId") != session or not isinstance(chat, dict)
            or chat.get("sessionId") != session or not _identifier(chat.get("operationId"))
            or receipt.get("delivery") not in ("admitted_queued", "admitted_submitted")):
        raise ExecutorError("Cannot verify the Orca send receipt")
    return {"request_id": request, "message_id": chat["operationId"]}


def wait_executor(binding: dict, request_id: str) -> dict:
    """Query only the original send receipt. The host scopes it to the caller."""
    session = binding.get("session_id")
    if (not _request_id(request_id) or not _identifier(session) or binding.get("host") != local_host()
            or not binding.get("runtime_id")):
        raise ExecutorError("Invalid local Orca wait address")
    result = _executor_call(binding, "wait", request_id, "--timeout", "1")
    state, outcome = result.get("status"), result.get("outcome")
    if (result.get("requestId") != request_id or state not in ("done", "timed_out", "unproven", "fenced", "refused")
            or result.get("orcaSessionId", session if state in ("unproven", "refused") else None) != session
            or state == "done" and outcome not in ("success", "failure", "cancellation")
            or state != "done" and outcome is not None):
        raise ExecutorError("Cannot verify the Orca wait receipt", request_id=request_id)
    return {"request_id": request_id, "state": state, "outcome": outcome}


def local_status(*, timeout: float = _CLI_TIMEOUT) -> tuple[dict, str]:
    status, runtime_id = _metadata("status", timeout=timeout)
    target, runtime = status.get("target"), status.get("runtime")
    if (not isinstance(target, dict) or target.get("kind") != "local"
            or not isinstance(runtime, dict) or runtime.get("reachable") is not True
            or runtime.get("runtimeId") != runtime_id):
        raise ValueError("Local Orca runtime is unavailable")
    return status, runtime_id


def _binding(bot: str | None, *, caller: bool) -> Binding:
    if caller and not os.environ.get(_SESSION_ID, "").strip():
        raise ValueError("Run this from the Orca Bot's owner Home Chat")
    status, runtime_id = local_status()
    # Orca can report a live continuation in status while bot chats uses the chat root.
    running = status.get("caller")
    if caller and (not isinstance(running, dict) or running.get("live") is not True):
        raise ValueError("Run this from the Orca Bot's owner Home Chat")

    result, _ = _metadata("bot", "list", runtime_id=runtime_id)
    bots = _rows(result, "bots")
    if bot is None:
        matches = [row for row in bots if row.get("self") is True]
    else:
        matches = [row for row in bots if row.get("id") == bot]
        if not matches and caller:
            matches = [row for row in bots if isinstance(row.get("name"), str)
                       and row["name"].lower() == bot.lower()]
    if len(matches) != 1:
        raise ValueError("Cannot identify a unique Orca Bot")
    selected = matches[0]
    bot_id, name = selected.get("id"), selected.get("name")
    if ("server" in selected or selected.get("paused") is not False
            or not isinstance(bot_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", bot_id)
            or not isinstance(name, str) or not name.strip()):
        raise ValueError("Cannot verify an active local Orca Bot")
    if caller and [row for row in bots if row.get("self") is True] != [selected]:
        raise ValueError("Run this from the selected Orca Bot's owner Home Chat")

    result, _ = _metadata("bot", "chats", "--bot", bot_id, runtime_id=runtime_id)
    chats = _rows(result, "chats")
    homes = [row for row in chats if row.get("home") is True and row.get("homeOf") == "owner"
             and row.get("closed") is False]
    if result.get("bot") != name or len(homes) != 1:
        raise ValueError("Cannot identify a unique open Orca Bot owner Home Chat")
    home = homes[0]
    chat_id = home.get("id")
    if (not isinstance(chat_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", chat_id)
            or chat_id.startswith("bot-group-member-")
            or sum(row.get("id") == chat_id for row in chats) != 1):
        raise ValueError("Cannot identify a unique open Orca Bot owner Home Chat")
    if caller and [row for row in chats if row.get("self") is True] != [home]:
        raise ValueError("Run this from the selected Orca Bot's owner Home Chat")
    return Binding(local_host(), bot_id, chat_id)


def verify(bot: str) -> Binding:
    """Resolve a Bot selector and verify that its owner Home Chat is the caller."""
    return _binding(bot, caller=True)


def current() -> Binding:
    """Verify the caller's Bot and owner Home Chat."""
    return _binding(None, caller=True)


def verify_current(binding: Binding) -> None:
    if binding != current():
        raise ValueError("The Orca Bot or Home Chat has changed")


def available(binding: Binding) -> bool:
    """Check if the registered Bot and owner Home Chat are still available locally."""
    try:
        return binding.host == local_host() and binding == _binding(binding.bot_id, caller=False)
    except ValueError:
        return False


@contextmanager
def _queue(repo: str, *, write: bool = False):
    import hashlib
    import sqlite3

    from dkitchen.config import state_root

    directory = state_root() / "orca"
    path = directory / (hashlib.sha256(repo.encode()).hexdigest() + ".sqlite3")
    if write:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not path.exists():
            path.touch(mode=0o600)
    try:
        with closing(sqlite3.connect(path if write or path.exists() else ":memory:")) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            db.execute("""CREATE TABLE IF NOT EXISTS messages (
                id TEXT PRIMARY KEY, role TEXT NOT NULL, generation INTEGER NOT NULL,
                sender TEXT, text TEXT NOT NULL, time_ns INTEGER NOT NULL,
                state TEXT NOT NULL DEFAULT 'queued', batch_id TEXT, claim_generation INTEGER
            )""")
            if write:
                db.execute("CREATE TABLE IF NOT EXISTS reviews (batch_id TEXT PRIMARY KEY, receipt TEXT)")
            yield db
    except sqlite3.Error as exc:
        raise ValueError(f"Cannot access Orca inbox: {exc}") from exc


def enqueue(event: dict) -> dict:
    key = event["client_message_id"]
    with _queue(event["repo"], write=True) as db:
        # A crash can leave a committed watch batch in the cursor file as well as in the inbox.
        db.execute("""INSERT INTO messages(id, role, generation, sender, text, time_ns)
                      VALUES(?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO NOTHING""",
                   (key, event["role"], event["generation"], event["sender"], event["message"], time.time_ns()))
    return {"outcome": "inbox_queued", "message_id": key}


def handed_over(repo: str, batch: str) -> None:
    with _queue(repo, write=True) as db:
        db.execute("UPDATE messages SET state='handed_over' WHERE batch_id=? AND state='needs_review'", (batch,))


def claim(repo: str, role: str, generation: int, *, resume: str | None = None, handoff: bool = False) -> dict:
    """Reserve before output. An interrupted native handoff must never reappear in a fresh claim."""
    with _queue(repo, write=resume is None) as db:
        batch = resume if resume is not None else str(uuid4())
        if resume is None:
            state = "needs_review" if handoff else "claimed"
            db.execute("""UPDATE messages SET state=?, batch_id=?, claim_generation=?
                          WHERE role=? AND state='queued'""", (state, batch, generation, role))
        messages = [dict(row) for row in db.execute(
            """SELECT id, sender, text, time_ns FROM messages
               WHERE batch_id=? AND role=? AND claim_generation=?
               AND state IN ('claimed','needs_review') ORDER BY rowid""",
            (batch, role, generation))]
        if resume is not None and not messages:
            raise ValueError("No open batch for this role and generation")
    return {"batch_id": batch if messages else None, "messages": messages}


def batch_role(repo: str, batch: str) -> str:
    with _queue(repo) as db:
        row = db.execute("SELECT role FROM messages WHERE batch_id=?", (batch,)).fetchone()
        if row is None:
            raise ValueError("Unknown Orca batch in this kitchen")
        return row["role"]


def review(repo: str, role: str, generation: int, batch: str) -> dict:
    """Reserve one external attempt. A second invocation must not authorize another attempt."""
    with _queue(repo, write=True) as db:
        changed = db.execute("""UPDATE messages SET state='needs_review'
                                WHERE batch_id=? AND role=? AND claim_generation=? AND state='claimed'""",
                             (batch, role, generation))
        if not changed.rowcount:
            raise ValueError("Batch is not a fresh claim for this role. Check the outcome before acting")
        db.execute("INSERT INTO reviews(batch_id) VALUES(?)", (batch,))
    return {"state": "needs_review", "batch_id": batch}


def acknowledge(repo: str, role: str, generation: int, batch: str, *, receipt: str | None = None) -> dict:
    with _queue(repo, write=True) as db:
        action = db.execute("SELECT receipt FROM reviews WHERE batch_id=?", (batch,)).fetchone()
        if action and not action["receipt"]:
            if not receipt or not receipt.strip():
                raise ValueError("Verify the external result first, then acknowledge with --receipt REFERENCE")
            db.execute("UPDATE reviews SET receipt=? WHERE batch_id=?", (receipt.strip(), batch))
        elif receipt is not None and (not action or action["receipt"] != receipt.strip()):
            raise ValueError("No matching external action or the batch already has a different receipt")
        changed = db.execute("""UPDATE messages SET state='acknowledged'
                                WHERE batch_id=? AND role=? AND claim_generation=?
                                AND state IN ('claimed','needs_review','acknowledged')""", (batch, role, generation))
        if not changed.rowcount:
            raise ValueError("Orca batch does not belong to this role and generation")
    return {"state": "acknowledged", "batch_id": batch}


def delivery(repo: str, message_id: str) -> dict:
    from dkitchen import ding, roles
    with ding.writer(roles.registry(repo), blocking=True), _queue(repo) as db:
        row = db.execute("SELECT role, state, batch_id, claim_generation FROM messages WHERE id=?",
                         (message_id,)).fetchone()
        if not row:
            return {"state": "unknown"}
        result = dict(row)
        if row["batch_id"] and db.execute("SELECT 1 FROM sqlite_master WHERE name='reviews'").fetchone():
            review = db.execute("SELECT receipt FROM reviews WHERE batch_id=?", (row["batch_id"],)).fetchone()
            if review:
                result["receipt"] = review["receipt"]
        if row["state"] == "claimed":
            owner = roles.holder(row["role"], repo)
            if not owner or owner.get("generation") != row["claim_generation"]:
                result["state"] = "needs_review"
        return result


def outstanding(repo: str, role: str, generation: int) -> dict:
    with _queue(repo) as db:
        queued = db.execute("SELECT count(*) FROM messages WHERE role=? AND state='queued'", (role,)).fetchone()[0]
        claims = db.execute("""SELECT id, batch_id, claim_generation, state FROM messages
                               WHERE role=? AND state IN ('claimed','needs_review')""", (role,)).fetchall()
    active = [row["batch_id"] for row in claims if row["claim_generation"] == generation and row["state"] == "claimed"]
    review = [row["id"] for row in claims if row["claim_generation"] != generation or row["state"] == "needs_review"]
    review_batches = {row["batch_id"] for row in claims
                      if row["claim_generation"] == generation and row["state"] == "needs_review"}
    return {"pending": queued, "claimed": len(active), "batches": sorted(set(active)),
            "needs_review": len(review), "review_ids": review, "review_batches": sorted(review_batches)}


def has_mail(repo: str, role: str) -> bool:
    with _queue(repo) as db:
        return db.execute("SELECT 1 FROM messages WHERE role=? AND state='queued' LIMIT 1", (role,)).fetchone() is not None
