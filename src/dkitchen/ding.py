"""Message agent sessions and wake them after tasks: Codex sessions via Codex App Server, Claude Code sessions
via a file inbox their background `ding inbox --wait` reads."""

import argparse
import json
import math
import os
import re
import shlex
import shutil
import signal
import string
import subprocess
from pathlib import Path
import socket
import sys
import time
import unicodedata
from uuid import UUID, uuid4

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Iterator

import fcntl

from dkitchen import inbox, orca


SOCKET_DIRECTORY = Path(f"/tmp/codex-daemon-{os.getuid()}")
ISSUE_REPOSITORY = r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+"
STATUS_FIELDS = "Status,Waiting on,Key numbers,Next"
SHELL_PROGRAMS = {"sh", "bash", "dash", "zsh", "fish", "ksh", "csh", "tcsh"}
NO_LISTENER_EXIT = 3  # `ding send`: queued in a Claude Code inbox that no `ding inbox --wait` reads yet
MAX_TARGET_CANDIDATES = 20
SENDMESSAGE_ADDRESS = re.compile(r"^(?:uds|bridge|did):")
ISSUE_MAP_WORKERS = 4  # bounded concurrent page fetches for open-issue comment scans


class AppServerError(ValueError):
    pass


class AppServerUnavailable(ValueError):
    pass


class AppServerAccessDenied(AppServerUnavailable):
    """A WebSocket upgrade was refused with HTTP 401 or 403."""


class AppServerUnauthorized(AppServerAccessDenied):
    pass


class NoFinalReply(ValueError):
    pass


class MultipleSocketsError(ValueError):
    def __init__(self, message: str, sockets: list[str]):
        super().__init__(message)
        self.sockets = sockets


@contextmanager
def writer(path: Path, *, blocking: bool = False) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with os.fdopen(os.open(path, os.O_CREAT | os.O_RDWR | os.O_APPEND, 0o600), "a+") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError as error:
            raise RuntimeError(
                f"another writer is active for {path.parent}"
            ) from error
        yield


def append_jsonl(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(value, ensure_ascii=False, sort_keys=True) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    _fsync_directory(path.parent)


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _socket_alive(path: Path, timeout: float = 1.0) -> bool:
    try:
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(timeout)
            sock.connect(str(path))
        return True
    except OSError:
        return False


def discover_socket(directory: Path) -> str:
    candidates = sorted(path for path in directory.glob("*") if path.is_socket())
    if len(candidates) == 1:
        return str(candidates[0])
    if len(candidates) == 0:
        raise ValueError(
            f"Found 0 App Server sockets in {directory}; "
            "pass --socket with an existing App Server socket path."
        )
    live = [path for path in candidates if _socket_alive(path)]
    if len(live) == 1:
        return str(live[0])
    if len(live) > 1:
        listing = ", ".join(str(path) for path in live)
        raise MultipleSocketsError(
            f"Found {len(live)} live App Server sockets in {directory}: {listing}; "
            "pass --socket with an existing App Server socket path.",
            [str(path) for path in live],
        )
    raise ValueError(
        f"Found {len(candidates)} App Server sockets in {directory} (0 live); "
        "pass --socket with an existing App Server socket path."
    )


def initialize(ws, *, deadline: float | None = None):
    request_id = 0

    def call(method, params):
        nonlocal request_id
        call_deadline = min(time.monotonic() + 60, deadline) if deadline is not None else time.monotonic() + 60
        request_id += 1
        remaining = call_deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Timed out reading the Codex session.")
        ws.settimeout(remaining)
        ws.send(json.dumps({"id": request_id, "method": method, "params": params}))
        while True:
            remaining = call_deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Timed out reading the Codex session.")
            ws.settimeout(remaining)
            raw = ws.recv()
            if not raw:
                raise AppServerUnavailable("App Server closed the connection before replying.")
            response = json.loads(raw)
            if not isinstance(response, dict):
                raise ValueError("Malformed App Server response.")
            if response.get("id") != request_id:
                continue
            if "error" in response:
                error = response["error"]
                if (not isinstance(error, dict) or type(error.get("code")) is not int
                        or not isinstance(error.get("message"), str)):
                    raise ValueError("Malformed App Server error.")
                raise AppServerError(f"App Server error: {error}")
            result = response.get("result")
            if not isinstance(result, dict):
                raise ValueError("Malformed App Server result.")
            return result

    call("initialize", {
        "clientInfo": {"name": "ding", "version": "1"},
        "capabilities": {"experimentalApi": True},
    })
    ws.send(json.dumps({"method": "initialized"}))
    return call


def read_status(call, thread_id: str) -> dict:
    result = call("thread/read", {"threadId": thread_id, "includeTurns": False})
    thread = result.get("thread")
    status = thread.get("status") if isinstance(thread, dict) else None
    if not isinstance(status, dict) or not isinstance(status.get("type"), str):
        raise ValueError("Malformed App Server thread status.")
    return status


def read_info(call, thread_id: str) -> dict:
    """A session's ID, name (None when unnamed), working directory, and status."""
    result = call("thread/read", {"threadId": thread_id, "includeTurns": False})
    thread = result.get("thread")
    info = thread_metadata(thread)
    if info["id"] != thread_id:
        raise ValueError("App Server returned a different thread.")
    return {**info, "name": thread.get("name") or None}


def read_reply(call, thread_id: str) -> str:
    cursor = None
    seen_cursors = set()
    while True:
        params = {
            "threadId": thread_id, "limit": 1,
            "sortDirection": "desc", "itemsView": "full",
        }
        if cursor is not None:
            params["cursor"] = cursor
        page = call("thread/turns/list", params)
        turns = page.get("data")
        if not isinstance(turns, list):
            raise ValueError("Malformed App Server turns page.")
        for turn in turns:
            if not isinstance(turn, dict) or not isinstance(turn.get("items"), list):
                raise ValueError("Malformed App Server turn.")
            for item in reversed(turn["items"]):
                if not isinstance(item, dict):
                    raise ValueError("Malformed App Server item.")
                if item.get("type") == "agentMessage" and item.get("phase") == "final_answer":
                    if not isinstance(item.get("text"), str):
                        raise ValueError("Malformed App Server final reply.")
                    return item["text"]
        cursor = page.get("nextCursor")
        if cursor is None:
            raise NoFinalReply("No final reply found in this thread.")
        if not isinstance(cursor, str) or not cursor or cursor in seen_cursors:
            raise ValueError("Malformed App Server pagination cursor.")
        seen_cursors.add(cursor)


@contextmanager
def app_server(path: str, *, deadline: float | None = None):
    try:
        import websocket
    except ImportError as exc:
        raise ValueError("Missing websocket-client; reinstall dkitchen with its dependencies.") from exc
    try:
        with socket.socket(socket.AF_UNIX) as sock:
            timeout = min(15, deadline - time.monotonic()) if deadline is not None else 15
            if timeout <= 0:
                raise TimeoutError("Timed out confirming message execution.")
            sock.settimeout(timeout)
            sock.connect(path)
            try:
                ws = websocket.create_connection(
                    "ws://localhost/", socket=sock, timeout=timeout, suppress_origin=True,
                )
            except websocket.WebSocketBadStatusException as exc:
                if exc.status_code == 401:
                    raise AppServerUnauthorized(f"{path}: WebSocket handshake returned 401 Unauthorized") from exc
                if exc.status_code == 403:
                    raise AppServerAccessDenied(f"{path}: WebSocket handshake returned 403 Forbidden") from exc
                raise
            # recv() strictly decodes text as UTF-8; keep frame validation for close reasons.
            ws.cont_frame.skip_utf8_validation = True
            try:
                yield initialize(ws, deadline=deadline)
            finally:
                ws.close()
    except websocket.WebSocketException as exc:
        raise AppServerUnavailable(str(exc)) from exc


def query(thread_id: str, path: str, *, status_only: bool = False):
    with app_server(path) as call:
        return read_status(call, thread_id) if status_only else read_reply(call, thread_id)


def thread_metadata(thread: object) -> dict:
    if not isinstance(thread, dict):
        raise ValueError("Malformed App Server thread.")
    try:
        thread_id = str(UUID(thread["id"]))
    except (KeyError, ValueError, TypeError, AttributeError) as exc:
        raise ValueError("Malformed App Server thread ID.") from exc
    name, cwd, status = thread.get("name"), thread.get("cwd"), thread.get("status")
    if (name is not None and not isinstance(name, str)
            or not isinstance(cwd, str) or not os.path.isabs(cwd)
            or not isinstance(status, dict) or not isinstance(status.get("type"), str)):
        raise ValueError("Malformed App Server thread metadata.")
    return {"id": thread_id, "name": name or thread_id, "cwd": cwd, "status": status}


def list_threads(call, *, cwd: list[str] | None = None) -> list[dict]:
    threads = {}
    cursor = None
    seen_cursors = set()
    while True:
        params = {
            "limit": 100, "archived": False, "sortKey": "updated_at",
            "sortDirection": "desc", "modelProviders": [],
            "sourceKinds": ["cli", "vscode", "exec", "appServer", "subAgent",
                            "subAgentReview", "subAgentCompact", "subAgentThreadSpawn",
                            "subAgentOther", "unknown"],
            "useStateDbOnly": True,
        }
        if cursor is not None:
            params["cursor"] = cursor
        if cwd is not None:
            params["cwd"] = cwd
        page = call("thread/list", params)
        if not isinstance(page.get("data"), list):
            raise ValueError("Malformed App Server threads page.")
        for thread in page["data"]:
            metadata = thread_metadata(thread)
            threads.setdefault(metadata["id"], metadata)
        cursor = page.get("nextCursor")
        if cursor is None:
            return list(threads.values())
        if not isinstance(cursor, str) or not cursor or cursor in seen_cursors:
            raise ValueError("Malformed App Server pagination cursor.")
        seen_cursors.add(cursor)


def board_threads(call, roots: list[Path], exclude=()) -> list[dict]:
    if not roots:
        return []
    loaded = {}
    cursor = None
    seen_cursors = set()
    while True:
        params = {"limit": 100}
        if cursor is not None:
            params["cursor"] = cursor
        page = call("thread/loaded/list", params)
        if not isinstance(page.get("data"), list):
            raise ValueError("Malformed App Server loaded threads page.")
        for value in page["data"]:
            try:
                loaded[str(UUID(value))] = None
            except (ValueError, TypeError, AttributeError) as exc:
                raise ValueError("Malformed App Server loaded thread ID.") from exc
        cursor = page.get("nextCursor")
        if cursor is None:
            break
        if not isinstance(cursor, str) or not cursor or cursor in seen_cursors:
            raise ValueError("Malformed App Server pagination cursor.")
        seen_cursors.add(cursor)
    directories = set()
    for thread_id in loaded:
        if thread_id in exclude:
            continue
        result = call("thread/read", {"threadId": thread_id, "includeTurns": False})
        thread = thread_metadata(result.get("thread"))
        if thread["id"] != thread_id:
            raise ValueError("App Server returned a different thread ID.")
        if any(Path(thread["cwd"]).resolve().is_relative_to(root) for root in roots):
            directories.add(thread["cwd"])
    if not directories:
        return []
    return [thread for thread in list_threads(call, cwd=sorted(directories))
            if thread["id"] not in exclude and thread["status"]["type"] in {"idle", "active"} and any(
                Path(thread["cwd"]).resolve().is_relative_to(root) for root in roots)]


def _repository_roots_and_config(*, load_outside_git: bool = False) -> tuple[list[Path], object | None, Exception | None]:
    cwd = Path.cwd().resolve()
    try:
        roots = worktrees(None)
    except FileNotFoundError:
        roots = []
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or "").lower()
        if "not a git repository" not in detail and "bare repository" not in detail:
            raise
        roots = []
    top = max((path for path in roots if cwd.is_relative_to(path) and ".git" not in cwd.relative_to(path).parts),
              key=lambda path: len(path.parts), default=None)
    if top is None:
        if not load_outside_git:
            return [cwd], None, None
        from dkitchen import config
        try:
            return [cwd], config.load(root=cwd), None
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            return [cwd], None, exc
    # The board covers the same kitchen and linked code checkouts from each worktree.
    from dkitchen import config

    try:
        settings = config.load(root=top)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return roots, None, exc
    if settings.code_repositories or (settings.split and settings.code_root is not None):
        for other in (settings.root, *(view.code_root for view in settings.code_configs())):
            if other is None or other.resolve() in roots:
                continue
            try:
                roots += [path for path in worktrees(other) if path not in roots]
            except (OSError, subprocess.SubprocessError) as exc:
                print(f"ding: cannot list the worktrees of {other}: {exc}", file=sys.stderr)
    return roots, settings, None


def repository_roots() -> list[Path]:
    return _repository_roots_and_config()[0]


_DEFAULT_REPOSITORY_ROOTS = repository_roots


def worktrees(checkout: Path | None) -> list[Path]:
    """Every worktree of the repository at checkout (default: the working directory's)."""
    result = subprocess.run(["git", "-c", "core.quotePath=false", "worktree", "list", "--porcelain"],
                            cwd=checkout, capture_output=True, text=True, timeout=10, check=True)
    paths = []
    for stanza in result.stdout.replace("\r\n", "\n").split("\n\n"):
        lines = stanza.splitlines()
        if any(line == "bare" for line in lines):
            continue
        for line in lines:
            if line.startswith("worktree "):
                paths.append(line[len("worktree "):])
    if any(path.startswith('"') for path in paths):
        import ast
        return [Path(ast.literal_eval(path) if path.startswith('"') else path).resolve() for path in paths]
    return [Path(path).resolve() for path in paths]


def gh_json(arguments: list[str]):
    from dkitchen import github

    result = subprocess.run(["gh", *arguments], capture_output=True, text=True, timeout=60)
    if result.returncode:
        default_resource = (
            "graphql"
            if (
                list(arguments[:2]) == ["api", "graphql"]
                or list(arguments[:1]) == ["issue"]
                or "graphql:" in (result.stderr or "").lower()
            )
            else "core"
        )
        github.check_cli_rate_limit(result, default_resource=default_resource)
        raise ValueError(f"gh failed: {result.stderr.strip()}")
    return json.loads(result.stdout)


def gh_records(resource: str) -> list[dict]:
    from dkitchen import github

    pages = github.retry_transient(
        lambda _timeout: gh_json(["api", "--paginate", "--slurp", resource]),
        max_attempts=2,
    )
    if not isinstance(pages, list) or any(not isinstance(page, list) for page in pages):
        raise ValueError("Malformed gh pagination result.")
    records = [record for page in pages for record in page]
    if any(not isinstance(record, dict) for record in records):
        raise ValueError("Malformed gh record.")
    return records


def github_repository() -> str:
    """The kitchen repo, which holds the tickets, for the directory `ding` runs in."""
    from dkitchen import config

    repo = config.load().kitchen_repo()
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
        raise ValueError("Malformed gh repository name.")
    return repo


def ticket_body(repo: str, number: int) -> str:
    issue = gh_json(["api", f"repos/{repo}/issues/{number}"])
    if not isinstance(issue, dict):
        raise ValueError("Malformed gh issue.")  # noqa: TRY004 - callers handle malformed gh data as ValueError
    return issue.get("body") or ""


def ticket_state(reference: str) -> str:
    """`open` or `closed` for a ticket named OWNER/REPO#N."""
    issue = gh_json(["api", f"repos/{reference.replace('#', '/issues/')}"])
    if not isinstance(issue, dict) or issue.get("state") not in {"open", "closed"}:
        raise ValueError(f"Malformed gh issue {reference}.")
    return issue["state"]


def dependency_references(body: str, label: str, repo: str) -> list[str]:
    """The tickets, as OWNER/REPO#N, on the body's first line that starts with `label` (width-normalized)."""
    prefix = unicodedata.normalize("NFKC", label).strip()
    for line in unicodedata.normalize("NFKC", body).splitlines():
        if line.strip().startswith(prefix):
            found = [f"{owner or repo}#{number}"
                     for owner, number in re.findall(rf"(?<![\w/.-])({ISSUE_REPOSITORY})?#([1-9][0-9]*)", line)]
            return list(dict.fromkeys(found))
    return []


def dependency_note(settings, repo: str, number: int, reason: str | None) -> str | None:
    """Refuse while a ticket on the body's `[watch] depends_line` line is open. With a reason, the line to leave
    on the ticket instead; None when nothing is open."""
    references = dependency_references(ticket_body(repo, number), settings.watch.depends_line, repo)
    still_open = [reference for reference in references if ticket_state(reference) == "open"]
    if not still_open:
        return None
    named = ", ".join(still_open)
    if reason is None:
        raise ValueError(f"{repo}#{number} depends on tickets that are still open: {named}; finish them first, or "
                         "pass --deps-open REASON to go ahead and leave the reason on the ticket")
    return f"Dependencies still open at dispatch: {named}. Reason: {reason}"


def ownership_note(repo: str, number: int, *, replace: bool = False, deps_open: str | None = None) -> str:
    claim = (f"ding claim {repo}#{number}" + (" --replace" if replace else "")
             + (f" --deps-open {shlex.quote(deps_open)}" if deps_open else ""))
    return (f"You own ticket {repo}#{number}. Before anything else, run `{claim}` "
            "and do what it prints.\n\n")


OWNER_LINE = re.compile(r"(?m)^[ \t]*(Codex|Claude|Agy) owner:[ \t]*([^\r\n]*)$")
ORCA_EXECUTOR = re.compile(r"(?im)^[ \t]*Orca executor[ \t]*:[ \t]*([^\r\n]*)$")
OWNER_PREFIX = {"Codex": "", "Claude": inbox.PREFIX, "Agy": inbox.AGY_PREFIX}


def owner_references(body: str | None) -> list[str]:
    """Owner lines in order: a Codex thread id as written, or `claude:<id>` / `agy:<id>` for an inbox session."""
    if body is None:
        return []
    if not isinstance(body, str):
        raise ValueError("Malformed gh issue body.")  # noqa: TRY004 - callers handle malformed gh data as ValueError
    body = body.replace("\r\n", "\n")
    lines = OWNER_LINE.findall(body)
    markers = ORCA_EXECUTOR.findall(body)
    if markers:
        if len(markers) == 1 and not lines and markers[0].startswith("worker "):
            # A Worker address is local to ding. It is never a provider session ID.
            return [orca.CHAT_PREFIX + str(UUID(markers[0].removeprefix("worker ").strip()))]
        try:
            thread = str(UUID(markers[0].strip().strip("`")))
            if (len(markers) != 1 or len(lines) != 1 or lines[0][0] != "Codex"
                    or str(UUID(lines[0][1].strip().strip("`"))) != thread
                    or any(str(UUID(value)) != thread for value in session_references(body))):
                raise ValueError
        except ValueError as exc:
            raise ValueError("Invalid or conflicting Orca executor marker and Codex signature") from exc
        return [orca.CHAT_PREFIX + thread]
    return [OWNER_PREFIX[kind] + value.strip().strip("`") for kind, value in lines]


def valid_owner(value: str) -> str:
    """The owner as a canonical target, or ValueError."""
    if value.startswith(orca.CHAT_PREFIX):
        return orca.CHAT_PREFIX + str(UUID(value.removeprefix(orca.CHAT_PREFIX)))
    if inbox.is_target(value):
        return inbox.target(value)
    return str(UUID(value))


def ticket_owners(repo: str, number: int) -> list[str]:
    """Every distinct session an owner line on the ticket has named, oldest first."""
    issue = gh_json(["api", f"repos/{repo}/issues/{number}"])
    if not isinstance(issue, dict):
        raise ValueError("Malformed gh issue.")
    owners = []
    for record in [issue, *gh_records(f"repos/{repo}/issues/{number}/comments?per_page=100")]:
        for value in owner_references(record.get("body")):
            try:
                owner = valid_owner(value)
            except ValueError:
                continue
            if owner not in owners:
                owners.append(owner)
    return [owner for owner in owners if orca.CHAT_PREFIX + owner not in owners]


@dataclass(frozen=True)
class MissedWake:
    run_id: str
    record: str
    exit_code: int
    reason: str
    binding: dict

    def covered_by(self, repo: str, number: int, checks: list[orca.ExecutorStatus]) -> bool:
        thread = self.binding["thread_id"]
        # release_executor still requires explicit --failed for a verified failure.
        if not any(chat.thread_id == thread and chat.blocker in (None, orca.HANDBACK_REQUIRED)
                   and (chat.state == "done" or (chat.state == "failed" and chat.failed_receipt))
                   for chat in checks):
            return False
        current = orca._executor_record(orca.executor_path(thread))
        if not current or (self.binding["repo"], self.binding["ticket"]) != (repo, number):
            return False
        original = _worker_route_at(current, self.binding["dispatch_id"])
        return original is not None and same_executor(original, self.binding)


@dataclass(frozen=True)
class CodexProbeFailure:
    endpoint: str
    detail: str
    access_denied: bool = False

    def __str__(self) -> str:
        return f"{self.endpoint}: {self.detail}"


@dataclass(frozen=True)
class TicketOwnerStatus:
    owners: list[str]
    working: list[dict]
    idle_codex: list[dict]
    codex_unreachable: bool
    probe_errors: tuple[CodexProbeFailure, ...] = ()
    missing_codex: tuple[str, ...] = ()
    orca_owners: tuple[orca.ExecutorStatus, ...] = ()
    missed_wakes: tuple[MissedWake, ...] = ()
    restored_jobs: tuple[tuple[str, int], ...] = ()


def _is_active_codex_thread(thread: dict) -> bool:
    status = thread.get("status")
    return isinstance(status, dict) and status.get("type") == "active"


def live_owners(call, owners: list[str]) -> list[dict]:
    """The owners whose sessions are not archived."""
    if not owners:
        return []
    live = {thread["id"]: thread for thread in list_threads(call)}
    return [live[owner] for owner in owners if owner in live]


def executor_checks(repo: str, number: int, threads: list[str], *,
                    owners: tuple[str, ...] = ()) -> tuple[orca.ExecutorStatus, ...]:
    return _inspect_executors(repo, number, threads, owners)[0]


def _inspect_executors(repo: str, number: int, threads: list[str], owners: tuple[str, ...],
                       accepting: frozenset[str] = frozenset(), native_decisions: dict | None = None
                       ) -> tuple[tuple[orca.ExecutorStatus, ...], tuple[MissedWake, ...], tuple[tuple[str, int], ...]]:
    if not threads:
        return (), (), ()
    from dkitchen import copies, native_jobs

    deadline = time.monotonic() + 3
    checks = [orca.executor_status(repo, number, thread, deadline=deadline) for thread in threads]
    targets = {owner.removeprefix(orca.CHAT_PREFIX) for owner in owners} | set(threads)
    roots = copies.ticket_roots(repo, number, checks)
    try:
        runs = registered_runs(strict=True)
    except (OSError, ValueError) as exc:
        raise ValueError("Cannot verify Orca executor jobs") from exc
    missed, restored, blockers = [], [], []
    ticket = f"{repo}#{number}"
    for run in runs:
        owner = run["thread_id"].removeprefix(orca.CHAT_PREFIX)
        pinned = run.get("ticket")
        matches = pinned.lower() == ticket.lower() if pinned else owner in targets
        if (not matches
                and not any(Path(run["cwd"]).resolve().is_relative_to(root) for root in roots)):
            continue
        result = _run_result(run, strict=True)
        # A shared directory protects live processes, not a different ticket's wake.
        if pinned and not matches and result.state in {"notify_failed", "notify_unknown"}:
            continue
        if (result.state in native_jobs.UNRESOLVED and len(checks) == 1
                and not checks[0].blocker and checks[0].state in ("done", "failed")
                and native_jobs.belongs_to(run, ticket, owners)):
            if native_decisions is None:
                native_decisions = native_jobs.decisions(repo, number, threads[0])
            if native_jobs.acknowledged(run, result.state, native_decisions):
                continue
            blockers.append(native_jobs.blocker(run, number, result.state))
        elif result.missed and result.missed.covered_by(repo, number, checks):
            missed.append(result.missed)
        elif result.state == "lost" and run.get("run_id"):
            if run["thread_id"] in threads and (run["run_id"] in accepting or _acknowledged_loss(run, checks)):
                continue
            detail = f"ticket job lost {run['run_id']} (record: {run['record']})"
            if run["thread_id"] in threads:
                detail += f". Verify the result independently before using --lost-job {run['run_id']} --reason TEXT"
            blockers.append(detail)
        elif not result.state.startswith("exited("):
            blockers.append(f"ticket job {result.state} {run.get('run_id', '')}".rstrip())
        elif result.restored_exit is not None:
            restored.append((run["run_id"], result.restored_exit))
    if blockers:
        reason = ", ".join(blockers)
        return tuple(replace(chat, blocker=f"{chat.blocker}, {reason}" if chat.blocker else reason)
                     for chat in checks), (), ()
    return tuple(checks), tuple(missed), tuple(restored)


def _acknowledged_loss(run: dict, checks: list[orca.ExecutorStatus]) -> bool:
    thread = run["thread_id"]
    if not any(chat.thread_id == thread and not chat.blocker and chat.state in ("done", "failed")
               for chat in checks):
        return False
    binding = orca._executor_record(orca.executor_path(thread))
    return bool(binding and orca.valid_executor_fields(binding)
                and any(job["run_id"] == run["run_id"] for job in binding.get("lost_jobs", ())))


def orca_owner_threads(repo: str, number: int, owners: list[str]) -> list[str]:
    marked = [owner.removeprefix(orca.CHAT_PREFIX) for owner in owners if owner.startswith(orca.CHAT_PREFIX)]
    codex = (o for o in owners if not o.startswith(orca.CHAT_PREFIX) and not inbox.is_target(o))
    if any(is_orca_executor(owner) for owner in codex) or any(
            (kitchen, ticket) == (repo, number) and thread not in marked
            for kitchen, ticket, thread in orca.executor_keys()):
        raise ValueError("Orca executor binding conflicts with the ticket's owner history")
    return marked


def inspect_ticket_owners(repo: str, number: int, path: str | None, *,
                          owners: list[str] | None = None, accepting: frozenset[str] = frozenset(),
                          native_decisions: dict | None = None) -> TicketOwnerStatus:
    """Inspect a ticket's owners: who is working right now, which Codex owners are idle/unarchived,
    and whether Codex owners could not be fully verified across App Server sockets."""
    if owners is None:
        owners = ticket_owners(repo, number)
    marked = orca_owner_threads(repo, number, owners)
    codex = [owner for owner in owners if not inbox.is_target(owner) and not owner.startswith(orca.CHAT_PREFIX)]
    working: list[dict] = []
    idle_codex: list[dict] = []
    codex_unreachable = False
    probe_errors: list[CodexProbeFailure] = []
    missing_codex: list[str] = []
    chats, missed, restored = _inspect_executors(repo, number, marked, tuple(owners), accepting, native_decisions)
    working.extend({"id": orca.CHAT_PREFIX + chat.thread_id, "name": chat.name}
                   for chat in chats if chat.state == "working")
    if codex:
        codex_set = set(codex)
        # Orca handback needs every observed state to be idle or notLoaded. Native archival
        # still prefers a loaded daemon over a peer with an unrecognized state.
        rank = {"active": 3, "idle": 1, "notLoaded": 0}
        unknown_rank = 2 if chats else 0
        by_id: dict[str, tuple[int, str, dict]] = {}
        probed = 0
        try:
            sockets = socket_candidates(path)
        except (ValueError, OSError) as exc:
            codex_unreachable = True
            missing_codex = list(codex)
            print(f"ding: could not check the ticket's Codex owners ({', '.join(codex)}): {exc}; "
                  "if one of them still works the ticket, stop", file=sys.stderr)
        else:
            for sock in sockets:
                try:
                    with app_server(sock) as call:
                        threads = list_threads(call)
                    probed += 1
                except (ValueError, OSError) as exc:
                    reason = " ".join(str(exc).split()) or type(exc).__name__
                    probe_errors.append(CodexProbeFailure(sock, reason.removeprefix(f"{sock}: "),
                                                          access_denied=isinstance(exc, AppServerAccessDenied)))
                    continue
                for thread in threads:
                    tid = thread["id"]
                    if tid not in codex_set:
                        continue
                    status_type = thread.get("status", {}).get("type", "")
                    score = rank.get(status_type, unknown_rank)
                    prev = by_id.get(tid)
                    if prev is None or score > prev[0]:
                        by_id[tid] = (score, sock, thread)
            if probed == 0:
                codex_unreachable = True
                missing_codex = list(codex)
                detail = "; ".join(map(str, probe_errors)) if probe_errors else "no App Server socket"
                print(f"ding: could not check the ticket's Codex owners ({', '.join(codex)}): {detail}; "
                      "if one of them still works the ticket, stop", file=sys.stderr)
            else:
                for owner in codex:
                    entry = by_id.get(owner)
                    if entry is None:
                        missing_codex.append(owner)
                        continue
                    _, sock, thread = entry
                    if _is_active_codex_thread(thread):
                        working.append({"id": thread["id"], "name": thread.get("name")})
                    else:
                        idle_codex.append({
                            "id": thread["id"],
                            "name": thread.get("name"),
                            "socket": sock,
                            "status": thread.get("status", {}).get("type", "unknown"),
                        })
                if probe_errors and missing_codex:
                    codex_unreachable = True
                    detail = "; ".join(map(str, probe_errors))
                    print(f"ding: could not check the ticket's Codex owners ({', '.join(missing_codex)}): {detail}; "
                          "if one of them still works the ticket, stop", file=sys.stderr)
    for owner in owners:
        if not inbox.is_target(owner):
            continue
        kind = inbox.kind_of(owner) or "claude"
        title, running = None, False
        if kind == "agy":
            from dkitchen import agy
            conv = agy.get_conversation(owner)
            if agy.conversation_archived(conv):
                continue
            title = agy.conversation_title(conv)
            # A Desktop executor deep in a long turn may run no waiter for a while; it still works the ticket.
            running = agy.conversation_run_state(conv) == "RUN_STATE_RUNNING"
        if running or inbox.active(owner):
            name = title or (f"{inbox.label(kind)} session, running" if running else
                             f"{inbox.label(kind)} session, waiting or active in the last {inbox.ACTIVE_MINUTES} minutes")
            working.append({"id": owner, "name": name})
    return TicketOwnerStatus(
        owners=owners,
        working=working,
        idle_codex=idle_codex,
        codex_unreachable=codex_unreachable,
        probe_errors=tuple(probe_errors),
        missing_codex=tuple(missing_codex),
        orca_owners=chats,
        missed_wakes=missed,
        restored_jobs=restored,
    )


def live_ticket_owners(repo: str, number: int, path: str | None) -> list[dict]:
    """The ticket's owners still working: unarchived Codex sessions, or active Claude Code / Antigravity sessions."""
    status = inspect_ticket_owners(repo, number, path)
    for chat in status.orca_owners:
        if chat.blocker:
            raise ValueError(f"Cannot replace executor on {repo}#{number}: {chat.blocker}")
        # A retained Worker binding can still prove completion after its intent was lost.
        binding = orca._executor_record(orca.executor_path(chat.thread_id))
        if not binding:
            raise ValueError("Missing Orca executor binding")
        if "dispatch_id" in binding:
            row = dispatch_record(repo, number)
            if not row or row["phase"] != "claimed" or not same_executor(row, binding):
                raise ValueError("Cannot confirm the original Orca Worker dispatch")
            if not orca.valid_executor_fields(binding) or not binding["released"] or binding["pending"]:
                raise ValueError(f"Orca Worker handback is not confirmed. Check ding status --issue {number}")
    live_by_id = {owner["id"]: owner for owner in status.working}
    for owner in status.idle_codex:
        live_by_id.setdefault(owner["id"], {"id": owner["id"], "name": owner.get("name")})
    return [live_by_id[owner] for owner in status.owners if owner in live_by_id]


def create_sub_issue(repo: str, parent: int, title: str, body: str, rerun: bool = True) -> int:
    """Open a ticket with this body and attach it to parent as a sub-issue; `rerun` adds the `ding new --issue` hint."""
    child = gh_json(["api", f"repos/{repo}/issues", "-X", "POST", "-f", f"title={title}", "-f", f"body={body}\n"])
    if not isinstance(child, dict) or not isinstance(child.get("number"), int) or not isinstance(child.get("id"), int):
        raise ValueError("Malformed gh issue.")
    try:
        gh_json(["api", f"repos/{repo}/issues/{parent}/sub_issues", "-X", "POST", "-F", f"sub_issue_id={child['id']}"])
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        raise ValueError(f"opened #{child['number']} but could not confirm the parent link ({exc}). "
                         f"Check the link and if needed attach it to #{parent}"
                         + (f", then rerun with --issue {child['number']}" if rerun else "")) from exc
    print(f"ding: opened #{child['number']} under #{parent}", file=sys.stderr)
    return child["number"]


def session_references(body: str | None, label: str = "session") -> list[str]:
    if body is None:
        return []
    if not isinstance(body, str):
        raise ValueError("Malformed gh issue body.")
    return [value.strip().strip("`") for value in re.findall(
        rf"(?m)^[ \t]*Codex {re.escape(label)}:[ \t]*([^\r\n]*)$", body.replace("\r\n", "\n"))]


def issue_references(issue: dict, comments: list[dict]) -> tuple[str | None, dict, bool]:
    owner, candidates, malformed = None, {}, False
    marked = set()
    for index, record in enumerate([issue, *comments]):
        owners = owner_references(record.get("body"))
        if owners:
            owner = owners[-1]
            if owner.startswith(orca.CHAT_PREFIX):
                marked.add(owner.removeprefix(orca.CHAT_PREFIX))
        references = set()
        for value in session_references(record.get("body")):
            try:
                references.add(str(UUID(value)))
            except ValueError:
                malformed = True
        for thread_id in references:
            candidate = candidates.setdefault(thread_id, {"comments": 0})
            if index:
                candidate["comments"] += 1
            candidate["timestamp"] = record.get("created_at")
            candidate["url"] = record.get("html_url")
    if (owner and marked and not owner.startswith(orca.CHAT_PREFIX) and not inbox.is_target(owner)
            and valid_owner(owner) in marked):
        owner = orca.CHAT_PREFIX + valid_owner(owner)
    return owner, candidates, malformed


def issue_session(number: int, path: str | None = None, repo: str | None = None) -> str:
    repo = repo if repo is not None else github_repository()
    guard_dispatch(repo, number)
    issue = gh_json(["api", f"repos/{repo}/issues/{number}"])
    if not isinstance(issue, dict):
        raise ValueError("Malformed gh issue.")
    owner, candidates, malformed = issue_references(
        issue, gh_records(f"repos/{repo}/issues/{number}/comments?per_page=100"))
    if owner is not None:
        try:
            return valid_owner(owner)
        except ValueError as exc:
            raise ValueError(f"The last owner line in issue #{number} is not a valid session id.") from exc
    if malformed:
        raise ValueError(f"A Codex session line in issue #{number} is not a valid UUID.")
    if not candidates:
        raise ValueError(f"No Codex session line in issue #{number}. Candidates: none.")
    if len(candidates) == 1:
        return next(iter(candidates))
    metadata = {}
    try:
        for sock in socket_candidates(path):
            try:
                with app_server(sock) as call:
                    try:
                        for thread in list_threads(call):
                            metadata.setdefault(thread["id"], thread)
                    except (OSError, ValueError):
                        pass
                    for thread_id in candidates:
                        if thread_id in metadata:
                            continue
                        try:
                            result = call("thread/read", {"threadId": thread_id, "includeTurns": False})
                            thread = thread_metadata(result.get("thread"))
                            if thread["id"] == thread_id:
                                metadata[thread_id] = thread
                        except (OSError, ValueError):
                            pass
            except (OSError, ValueError):
                pass
    except (OSError, ValueError):
        pass
    rows = ["  ID\tNAME\tSTATUS\tCOMMENTS\tLAST_COMMENT\tLINK"]
    for thread_id, candidate in sorted(candidates.items()):
        thread = metadata.get(thread_id, {})
        cells = [thread_id, thread.get("name", "unknown"),
                 thread.get("status", {}).get("type", "unknown"), str(candidate["comments"]),
                 candidate["timestamp"], candidate["url"]]
        rows.append("  " + "\t".join(display_cell(cell) if isinstance(cell, str) and cell
                                  else "unknown" for cell in cells))
    raise ValueError(
        f"Issue #{number} references {len(candidates)} different Codex sessions without a Codex owner line. "
        "Candidates:\n" + "\n".join(rows) + "\nSpecify a session UUID or exact session name instead.")


def _configured_log_issue(repo: str) -> int | None:
    try:
        from dkitchen import config

        loaded = config.load()
        if loaded.log.issue and loaded.repository().lower() == repo.lower():
            return loaded.log.issue
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        pass
    return None


def _has_owner_line(comments: list[dict], number: int) -> bool:
    for comment in comments:
        if comment.get("issue_url") and int(comment["issue_url"].rsplit("/", 1)[-1]) != number:
            continue
        if owner_references(comment.get("body")):
            return True
    return False


def _fetch_issue_comments_parallel(repo: str, records: list[dict]) -> dict[int, list[dict]]:
    from dkitchen import github

    def fetch_page(task: tuple[int, int | None]) -> tuple[int, int | None, list[dict]]:
        number, page = task
        if page is None:
            return number, None, gh_records(f"repos/{repo}/issues/{number}/comments?per_page=100")
        data = github.rest_get(f"repos/{repo}/issues/{number}/comments?per_page=100&page={page}", ttl=0.0)
        if not isinstance(data, list) or any(not isinstance(item, dict) for item in data):
            raise ValueError("Malformed gh comments page.")
        return number, page, data

    def fetch_batch(tasks: list[tuple[int, int | None]], dest: dict[tuple[int, int], list[dict]]) -> None:
        if not tasks:
            return
        if len(tasks) == 1:
            number, page, data = fetch_page(tasks[0])
            dest[(number, page or 1)] = data
            return
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=min(ISSUE_MAP_WORKERS, len(tasks))) as pool:
            for number, page, data in pool.map(fetch_page, tasks):
                dest[(number, page or 1)] = data

    # Phase 1: check/fetch the last page of each issue first. If the last page already carries an
    # owner line, earlier pages cannot override the latest owner and need not be fetched.
    page_counts: dict[int, int] = {}
    fetched: dict[tuple[int, int], list[dict]] = {}
    first_wave: list[tuple[int, int | None]] = []
    for issue in records:
        number = issue["number"]
        total = issue.get("comments")
        if total == 0:
            page_counts[number] = 0
            continue
        if isinstance(total, int) and not isinstance(total, bool) and total > 0:
            last_page = (total + 99) // 100
            page_counts[number] = last_page
            cached = github.cached_issue_comments_page(repo, issue, last_page)
            if cached is not None:
                fetched[(number, last_page)] = cached
            else:
                first_wave.append((number, last_page))
        else:
            page_counts[number] = -1
            first_wave.append((number, None))
    fetch_batch(first_wave, fetched)

    # Phase 2: for multi-page issues without an owner line on the last page, fetch pages 1..last-1.
    second_wave: list[tuple[int, int | None]] = []
    owner_only_last: set[int] = set()
    for issue in records:
        number = issue["number"]
        last_page = page_counts[number]
        if last_page <= 1:
            continue
        if _has_owner_line(fetched.get((number, last_page), []), number):
            owner_only_last.add(number)
            continue
        for page in range(1, last_page):
            cached = github.cached_issue_comments_page(repo, issue, page)
            if cached is not None:
                fetched[(number, page)] = cached
            else:
                second_wave.append((number, page))
    fetch_batch(second_wave, fetched)

    by_issue: dict[int, list[dict]] = {}
    for issue in records:
        number = issue["number"]
        last_page = page_counts[number]
        if last_page == 0:
            by_issue[number] = []
        elif last_page < 0:
            by_issue[number] = fetched.get((number, 1), [])
        elif number in owner_only_last:
            by_issue[number] = fetched.get((number, last_page), [])
        else:
            comments: list[dict] = []
            for page in range(1, last_page + 1):
                comments.extend(fetched.get((number, page), []))
            by_issue[number] = comments
    return by_issue


def issue_map(repo: str | None = None, *, raise_errors: bool = False) -> dict[str, set[int]]:
    try:
        repo = repo or github_repository()
        issues = gh_records(f"repos/{repo}/issues?state=open&per_page=100")
        log_issue = _configured_log_issue(repo)
        records = [issue for issue in issues
                   if "pull_request" not in issue and issue.get("number") != log_issue]
        comments_by_issue = _fetch_issue_comments_parallel(repo, records) if records else {}
        mapping = {}
        for issue in records:
            number = issue["number"]
            raw_comments = comments_by_issue.get(number, [])
            comments = [comment for comment in raw_comments
                        if not comment.get("issue_url")
                        or int(comment["issue_url"].rsplit("/", 1)[-1]) == number]
            owner, candidate_map, _ = issue_references(issue, comments)
            candidates = list(candidate_map)
            if owner is not None:
                try:
                    candidates = [valid_owner(owner)]
                except ValueError:
                    print(f"ding: issue #{number} has an invalid owner line; omitted from board.",
                          file=sys.stderr)
                    continue
            for thread_id in candidates:
                mapping.setdefault(thread_id, set()).add(number)
        return mapping
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, AttributeError, subprocess.TimeoutExpired) as exc:
        if raise_errors:
            raise
        print(f"ding: issue lookup failed: {' '.join(str(exc).split())}", file=sys.stderr)
        return {}


def display_cell(text: str) -> str:
    return json.dumps(text, ensure_ascii=False)[1:-1]


def normalize_target(target: str | None, issue: int | None) -> str | None:
    if issue is not None:
        target = f"#{issue}"
    if target and target.startswith("#"):
        if not re.fullmatch(r"#[1-9][0-9]*", target):
            raise ValueError("Issue target must be # followed by a positive issue number.")
        try:
            target = github_repository() + target
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            raise ValueError(
                f"'{target}' needs a GitHub repository in the current directory; "
                f"elsewhere use OWNER/REPO{target} or the issue URL. ({' '.join(str(exc).split())})"
            ) from exc
    if target and ("://" in target or target.startswith(("http:", "https:"))):
        match = re.fullmatch(
            rf"https://github\.com/({ISSUE_REPOSITORY})/(?:issues|pull)/([1-9][0-9]*)/?(?:\?[^#\s]*)?(?:#[^\r\n]*)?",
            target)
        if not match:
            raise ValueError("Issue URL must be https://github.com/OWNER/REPO/issues/NUMBER or /pull/NUMBER.")
        target = f"{match[1]}#{match[2]}"
    if target and re.match(r"[^\s/]*/", target) and "#" in target:
        match = re.fullmatch(rf"({ISSUE_REPOSITORY})#([1-9][0-9]*)", target)
        if not match or any(segment in {".", ".."} for segment in match[1].split("/")):
            raise ValueError("Issue target must be OWNER/REPO# followed by a positive issue number.")
    return target


def resolve_target(target: str | None, issue: int | None, path: str | None) -> str:
    target = normalize_target(target, issue)
    if target and target.startswith(orca.CHAT_PREFIX):
        raise ValueError("Use the issue number to inspect an Orca executor")
    if target and target.startswith(orca.PREFIX):
        raise ValueError("Use an Orca Bot address with send, or select the role with --role")
    if target and SENDMESSAGE_ADDRESS.match(target):
        raise ValueError(f"{target!r} is a SendMessage address, not a ding target; "
                         "use --role NAME, claude:<id>, agy:<id>, or '#N'.")
    if target and (inbox.is_target(target) or target.startswith("local_")):
        return inbox.target(target)
    try:
        thread_id = str(UUID(target))
    except (ValueError, TypeError, AttributeError):
        pass
    else:
        if is_orca_executor(thread_id):
            return orca.CHAT_PREFIX + thread_id
        # A bare UUID is a Codex thread unless an inbox waiter has run under it or recorded it as its transcript.
        if inbox.paths(thread_id)[2].exists():
            return inbox.target(thread_id, inbox.session_kind(thread_id))
        session = inbox.by_transcript(thread_id)
        return inbox.target(session, inbox.session_kind(session)) if session else thread_id
    if target and (match := re.fullmatch(rf"({ISSUE_REPOSITORY})#([1-9][0-9]*)", target)):
        return issue_session(int(match[2]), path, repo=match[1])
    primary, sockets = routing_sockets(path)
    if len(sockets) > 1:
        return _resolve_target_across_sockets(target, sockets, primary)
    with app_server(sockets[0]) as call:
        threads = list_threads(call)
    matches = [thread for thread in threads if display_cell(thread["name"]) == target]
    if len(matches) == 1:
        return matches[0]["id"]
    candidates = matches or threads
    shown = candidates[:MAX_TARGET_CANDIDATES]
    listing = "\n".join(f"  {display_cell(thread['name'])} ({thread['id']}) {display_cell(thread['cwd'])}"
                        for thread in shown) or "  none"
    if len(candidates) > MAX_TARGET_CANDIDATES:
        listing += (f"\n  ... and {len(candidates) - MAX_TARGET_CANDIDATES} more "
                    "(run 'ding board --all' to list all sessions)")
    raise ValueError(f"Found {len(matches)} sessions named {target!r}. Candidates:\n{listing}")


def reply_head(text: str) -> str:
    return re.split(r"\n[ \t]*\n", text.replace("\r\n", "\n"), maxsplit=1)[0].strip()


def run_registry() -> Path:
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "ding/runs.jsonl"


def worker_job_record(run_id: str) -> Path:
    return run_registry().parent / "run-receipts" / f"{UUID(run_id)}.jsonl"


def _write_job_event(record: Path, event: dict, receipt: Path | None) -> None:
    if receipt is None:
        append_jsonl(record, event)
        return
    append_jsonl(receipt, event)
    # The caller may have cleaned its scratch directory while the wrapper was sending the wake.
    try:
        if record.exists():
            append_jsonl(record, event)
    except OSError as exc:
        print(f"ding: job record copy failed ({record}): {exc}. Receipt: {receipt}", file=sys.stderr)


@contextmanager
def registered_run(thread_id: str, record: Path, progress: Path | None = None,
                   expect_hours: float | None = None, *, worker_receipt: bool = False,
                   native_client: str | None = None, ticket: str | None = None) -> Iterator[str]:
    registry = run_registry()
    registry.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    registry.parent.chmod(0o700)
    locks = registry.parent / "run-locks"
    locks.mkdir(exist_ok=True, mode=0o700)
    locks.chmod(0o700)
    run_id = str(uuid4())
    with writer(locks / f"{run_id}.lock"):
        _fsync_directory(locks)
        with writer(registry, blocking=True):
            registry.chmod(0o600)
            with registry.open("r+b") as handle:
                if handle.seek(0, os.SEEK_END):
                    handle.seek(-1, os.SEEK_END)
                    if handle.read(1) != b"\n":
                        handle.write(b"\n")
            append_jsonl(registry, {
                "event": "run_start", "run_id": run_id, "thread_id": thread_id,
                "record": str(record.resolve()), "pid": os.getpid(),
                "started_ns": time.time_ns(), "cwd": str(Path.cwd()),
                **({"worker_receipt": True} if worker_receipt else {}),
                **({"native_receipt": True, "client_message_id": native_client} if native_client else {}),
                **({"ticket": ticket} if ticket else {}),
                **({"progress": str(progress.resolve())} if progress is not None else {}),
                **({"expect_hours": expect_hours} if expect_hours is not None else {}),
            })
        yield run_id


def run_target(target: str) -> str:
    if target.startswith(orca.PREFIX):
        return orca.PREFIX + str(UUID(target.removeprefix(orca.PREFIX)))
    return valid_owner(target)


def registered_runs(*, strict: bool = False) -> list[dict]:
    """Every valid run_start row of the registry, oldest first."""
    registry = run_registry()
    try:
        lines = registry.read_bytes().splitlines()
    except FileNotFoundError:
        return []
    except OSError as exc:
        if strict:
            raise
        print(f"ding: run registry unavailable ({registry}): {exc}", file=sys.stderr)
        return []
    runs = []
    for number, line in enumerate(lines, 1):
        try:
            run = json.loads(line, object_pairs_hook=orca._unique_fields)
            if (not isinstance(run, dict) or run.get("event") != "run_start"
                    or any(not isinstance(run.get(key), str) for key in ("run_id", "thread_id", "record", "cwd"))
                    or str(UUID(run["run_id"])) != run["run_id"]
                    or run_target(run["thread_id"]) != run["thread_id"]
                    or not Path(run["record"]).is_absolute() or not Path(run["cwd"]).is_absolute()
                    or "worker_receipt" in run and run["worker_receipt"] is not True
                    or "native_receipt" in run and (run["native_receipt"] is not True or "worker_receipt" in run
                                                    or not orca._request_id(run.get("client_message_id")))
                    or "ticket" in run and (not run.get("native_receipt") or not isinstance(run["ticket"], str)
                                            or not re.fullmatch(rf"{ISSUE_REPOSITORY}#[1-9][0-9]*", run["ticket"]))
                    or type(run.get("pid")) is not int or run["pid"] <= 0
                    or type(run.get("started_ns")) is not int or run["started_ns"] <= 0
                    or "progress" in run and (not isinstance(run["progress"], str)
                                              or not Path(run["progress"]).is_absolute())
                    or "expect_hours" in run and (isinstance(run["expect_hours"], bool)
                                                  or not isinstance(run["expect_hours"], (int, float))
                                                  or not math.isfinite(run["expect_hours"]) or run["expect_hours"] <= 0)):
                raise ValueError("invalid run_start")
        except (ValueError, TypeError, AttributeError, UnicodeError) as exc:
            if strict:
                raise ValueError("Invalid run registry") from exc
            print(f"ding: invalid run registry row {number} ({registry}): {exc}", file=sys.stderr)
            continue
        runs.append(run)
    return runs


def latest_runs() -> dict[str, dict]:
    return {run["thread_id"]: run for run in registered_runs()}


@dataclass(frozen=True)
class RunResult:
    state: str
    missed: MissedWake | None = None
    restored_exit: int | None = None


# Older writers added the notification binding only after executor_route succeeded.
_LEGACY_UNSENT = (
    "Orca executor changed during job",
    "Failed Orca Worker is read-only. Check ding status before handback",
    "Orca worker moved, changed or is unavailable",
    "Orca executor is read-only: missing, changed, pending or released binding",
    "An Orca Worker without its worktree is read-only",
    "A completed Worker from an earlier Orca runtime is read-only",
)


def _missed_wake(run: dict, events: list[dict]) -> MissedWake | None:
    if len(events) != 2:
        return None
    exited, wake = events
    binding = exited.get("orca_binding")
    client = exited.get("client_message_id")
    common = {"event", "run_id", "thread_id", "client_message_id", "timestamp_ns", "orca_binding", "error"}
    if (exited["event"] != "task_exit" or wake["event"] != "notification" or wake["outcome"] != "failed"
            or not isinstance(binding, dict) or "dispatch_id" not in binding or not orca.valid_executor_fields(binding)
            or binding["pending"] or binding["released"] or binding["thread_id"] != run["thread_id"]
            or not orca._request_id(client) or wake.get("client_message_id") != client
            or exited.keys() - common - {"exit_code", "message"}
            or wake.keys() - common - {"outcome", "wait_state", "refusal_code"} - orca.WAKE_ALERTS):
        return None
    reason = wake.get("wait_state")
    alerts = wake.keys() & orca.WAKE_ALERTS
    if alerts and (len(alerts) != 1 or wake[next(iter(alerts))] is not True
                   or (reason, wake.get("refusal_code")) not in (("refused", "recipient_busy"), ("not_sent", None))):
        return None
    if "refusal_code" in wake and (reason != "refused" or wake["refusal_code"] not in orca.HandoffRefused.CODES):
        return None
    if "wait_state" not in wake and "orca_binding" not in wake and wake.get("error") in _LEGACY_UNSENT:
        reason = "not_sent"
    elif reason not in ("refused", "not_sent") or wake.get("orca_binding") != binding:
        return None
    return MissedWake(run["run_id"], run["record"], exited["exit_code"], reason, binding)


def _worker_read(events: list[dict]) -> bool:
    """An unread or unknown send can be reconciled by ding delivery for that same handoff."""
    exited, *receipts = events
    if exited["event"] != "task_exit" or not receipts:
        return False
    client = exited.get("client_message_id")
    binding = exited.get("orca_binding")
    message = receipts[-1].get("message_id")
    if (not orca._request_id(client) or not orca._identifier(message)
            or not isinstance(binding, dict) or not orca.valid_executor_fields(binding)
            or binding["thread_id"] != exited["thread_id"] or binding["pending"] or binding["released"]):
        return False
    confirmed = False
    for index, event in enumerate(receipts):
        if (event.get("client_message_id") != client or event.get("orca_binding") != binding
                or event.get("request_id") not in (None, client) or event.get("message_id") not in (None, message)
                or event["event"] != "notification" and not (index == 0 and event["event"] == "orca_request")):
            return False
        # Concurrent delivery checks can append the same confirmed read more than once.
        if (event["event"] == "notification" and event.get("outcome") == "accepted"
                and event.get("wait_state") == "done" and event.get("wait_outcome") == "success"
                and event.get("request_id") == client and event.get("message_id") == message):
            confirmed = True
        elif confirmed:
            return False
        elif (index == 0 and event["event"] == "notification" and event.get("outcome") == "failed"
              and "wait_state" not in event and "refusal_code" not in event):
            # A legacy writer could fail to persist a submitted request. Require a later read.
            continue
        elif (event.get("outcome") not in ("accepted", "unknown")
              or event.get("wait_state") not in ("unknown", "timed_out")):
            return False
    return confirmed


def _job_events(run: dict, path: Path, strict: bool, *, private: bool = False) -> list[dict]:
    if private and path.is_symlink():
        raise ValueError("unexpected link in private job receipts")
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        raw = b""
    lines = raw.splitlines()
    events = []
    for index, line in enumerate(lines):
        try:
            event = json.loads(line, object_pairs_hook=orca._unique_fields)
        except (json.JSONDecodeError, UnicodeError):
            if not strict and index == len(lines) - 1 and not raw.endswith(b"\n"):
                print(f"ding: ignoring incomplete run record tail ({run['record']})", file=sys.stderr)
                break
            raise
        if not private and isinstance(event, dict) and event.get("event") in {"preflight", "no_progress"}:
            continue
        if (not isinstance(event, dict) or not isinstance(event.get("run_id"), str)
                or not event["run_id"] or not isinstance(event.get("event"), str)):
            raise ValueError("invalid record event")
        if event.get("run_id") != run["run_id"]:
            if private:
                raise ValueError("saved receipt belongs to another job")
            continue
        if event.get("thread_id") != run["thread_id"]:
            raise ValueError("record thread_id does not match run")
        if run.get("native_receipt") and event.get("client_message_id") != run["client_message_id"]:
            raise ValueError("record client_message_id does not match run")
        events.append(event)
    return events


def _job_evidence(run: dict, strict: bool) -> tuple[list[dict], bool]:
    events = _job_events(run, Path(run["record"]), strict)
    if not run.get("worker_receipt") and not run.get("native_receipt"):
        return events, False
    saved = _job_events(run, worker_job_record(run["run_id"]), strict, private=True)
    if not events:
        return saved, bool(saved)
    if not saved or saved == events:
        return events, False
    # A failed caller-side append can leave a gap. The remaining events must match in order.
    saved_events = iter(saved)
    if all(event in saved_events for event in events):
        return saved, True
    if (run.get("worker_receipt") and saved[0] == events[0] and _worker_read(saved) and _worker_read(events)
            and saved[-1].get("message_id") == events[-1].get("message_id")):
        return saved, False
    raise ValueError("conflicting job receipts")


def run_state(run: dict, *, strict: bool = False) -> str:
    return _run_result(run, strict=strict).state


def _run_result(run: dict, *, strict: bool) -> RunResult:
    try:
        alive = False
        try:
            with (run_registry().parent / "run-locks" / f"{run['run_id']}.lock").open("r") as token:
                try:
                    fcntl.flock(token.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    alive = True
        except FileNotFoundError:
            pass
        if alive and strict:
            return RunResult("running")
        events, restored = _job_evidence(run, strict)
        task_exit, notification = None, None
        for event in events:
            if event.get("event") == "task_exit":
                if type(event.get("exit_code")) is not int:
                    raise ValueError("invalid task exit code")
                task_exit = event
            elif event.get("event") == "notification":
                if not isinstance(event.get("outcome"), str) or event["outcome"] not in {
                        "started", "accepted", "queued_behind_active", "skipped_active", "queue_failed",
                        "failed", "unknown", "queued", "inbox_queued", "no_listener", "role_moved"}:
                    raise ValueError("invalid notification outcome")
                notification = event
        if task_exit is None:
            if events:
                raise ValueError("job evidence without task_exit")
            return RunResult("running" if alive else "lost")
        if strict and (run.get("worker_receipt") or any(
                isinstance(e.get("orca_binding"), dict) and "dispatch_id" in e["orca_binding"] for e in events)):
            if _worker_read(events):
                return RunResult(f"exited({task_exit['exit_code']})",
                                 restored_exit=task_exit["exit_code"] if restored else None)
            if notification and notification["outcome"] == "failed":
                return RunResult("notify_failed", _missed_wake(run, events))
            return RunResult("notify_unknown")
        if notification is not None:
            if (strict and run.get("native_receipt") and notification["outcome"] == "inbox_queued"
                    and inbox.is_target(run["thread_id"]) and any(
                        item.get("id") == run["client_message_id"] for item in inbox.pending(run["thread_id"]))):
                return RunResult("notify_unknown")
            # no_listener: the wake waits in the Claude Code session's inbox, but nothing was there to read it.
            if (notification["outcome"] == "accepted" and notification.get("orca_binding")
                    and notification.get("wait_state") == "done"
                    and notification.get("wait_outcome") == "success"):
                return RunResult(f"exited({task_exit['exit_code']})")
            if (notification["outcome"] in {"unknown", "queued", "accepted"}
                    or strict and run.get("native_receipt") and notification["outcome"] == "queued_behind_active"):
                return RunResult("notify_unknown")
            if notification["outcome"] in {"queue_failed", "failed", "no_listener"}:
                return RunResult("notify_failed")
        elif strict or not alive:
            return RunResult("notify_unknown")
        return RunResult(f"exited({task_exit['exit_code']})",
                         restored_exit=task_exit["exit_code"] if restored else None)
    except (OSError, ValueError, UnicodeError) as exc:
        print(f"ding: run evidence unavailable ({run['record']}): {exc}", file=sys.stderr)
        return RunResult("unknown")


STALE_PROGRESS = 600


def short_time(value: object) -> str:
    """An ISO time as MM-DD HH:MM in its own zone, or the text unchanged."""
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).strftime("%m-%d %H:%M")
    except ValueError:
        return str(value)


def progress_age(data: dict, now: float | None = None) -> float | None:
    """Seconds since a progress-v1 file's `updated` time, or None when it has none."""
    updated = data.get("updated", {}).get("utc") if isinstance(data.get("updated"), dict) else None
    try:
        return (time.time() if now is None else now) - datetime.fromisoformat(
            str(updated).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def progress_summary(path: str, now: float | None = None) -> str:
    """One board cell from a progress-v1 file: stage done/total, rate, ETA, and a mark when it went quiet."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("schema") != "progress-v1":
            return "progress: unknown format"
    except FileNotFoundError:
        return "progress: no file yet"
    except (OSError, ValueError, UnicodeError):
        return "progress: unreadable"
    current = data.get("current") if isinstance(data.get("current"), dict) else None
    parts = []
    if current:
        total = current.get("total")
        parts.append(f"{current.get('name') or data.get('stage') or '?'} {current.get('done', '?')}/"
                     f"{'?' if total is None else total}")
        if current.get("failed"):
            parts.append(f"failed {current['failed']}")
    elif data.get("stage"):
        parts.append(str(data["stage"]))
    rate = data.get("rate_per_hour")
    if isinstance(rate, (int, float)) and not isinstance(rate, bool):
        parts.append(f"{rate:.0f}/h" if rate >= 10 else f"{rate:.1f}/h")
    eta = data.get("eta")
    if isinstance(eta, dict) and (eta.get("beijing") or eta.get("utc")):
        parts.append(f"ETA {short_time(eta.get('beijing') or eta.get('utc'))}")
    state = data.get("state")
    if state != "running":
        parts.append(str(state))
    else:
        age = progress_age(data, now)
        if age is None:
            parts.append("STALE? no update time")
        elif age > STALE_PROGRESS:
            parts.append(f"STALE {int(age // 60)}m")
    return " ".join(parts) or "progress: empty"


def executor_comment_heads(mapping: dict[str, set[int]], fields: tuple[str, ...]) -> dict[str, str]:
    numbers = sorted({number for issues in mapping.values() for number in issues})
    if not numbers:
        return {}
    try:
        repo = github_repository()
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"ding: executor comment lookup failed: {exc}", file=sys.stderr)
        return {}

    def fetch(number):
        try:
            result = gh_json(["issue", "view", str(number), "--repo", repo, "--json", "comments"])
            comments = result.get("comments") if isinstance(result, dict) else None
            if (not isinstance(comments, list) or any(not isinstance(comment, dict)
                    or not isinstance(comment.get("body"), str) for comment in comments)):
                raise ValueError("Malformed gh comments.")
            return number, comments
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            print(f"ding: executor comment lookup failed for #{number}: {exc}", file=sys.stderr)
            return number, None

    from concurrent.futures import ThreadPoolExecutor

    latest, uncertain = {}, set()
    with ThreadPoolExecutor(max_workers=4) as pool:
        for number, comments in pool.map(fetch, numbers):
            if comments is None:
                uncertain.update(thread_id for thread_id, issues in mapping.items() if number in issues)
                continue
            for ordinal, comment in enumerate(comments):
                owners = session_references(comment["body"], "owner")
                values = owners[-1:] if owners else session_references(comment["body"])
                ids = set()
                for value in values:
                    try:
                        ids.add(str(UUID(value)))
                    except ValueError:
                        continue
                ids = {thread_id for thread_id in ids if number in mapping.get(thread_id, set())}
                if not ids:
                    continue
                try:
                    created = datetime.fromisoformat(comment.get("createdAt", "").replace("Z", "+00:00"))
                    if created.tzinfo is None:
                        raise ValueError("missing timezone")
                    timestamp = created.timestamp()
                except (ValueError, TypeError, AttributeError, OverflowError, OSError):
                    print(f"ding: invalid executor comment timestamp for #{number}; using final reply", file=sys.stderr)
                    uncertain.update(ids)
                    continue
                order = timestamp, ordinal, number
                for thread_id in ids:
                    if thread_id not in latest or order >= latest[thread_id][0]:
                        latest[thread_id] = order, comment["body"]
    heads = {}
    for thread_id, (_, body) in latest.items():
        lines = body.replace("\r\n", "\n").lstrip().splitlines()
        if thread_id not in uncertain and len(lines) >= len(fields) and all(
                re.match(rf"^[ \t]*{re.escape(label)}:[ \t]*\S", line) for label, line in zip(fields, lines)):
            heads[thread_id] = " ".join(line.strip() for line in lines[:len(fields)])
    return heads


def ready_to_close(mapping: dict[str, set[int]], settings, *, named=(), bindings=None) -> set[int]:
    """The open tickets among those the board shows whose latest designer comment holds `[status] close_ok`."""
    from dkitchen import watch
    numbers = sorted({number for issues in mapping.values() for number in issues
                      if settings.status.close_ok or number in named})
    if not numbers:
        return set()
    try:
        repo = settings.repository()
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"ding: ready-to-close lookup failed: {exc}", file=sys.stderr)
        return set()

    def cleared(number):
        try:
            issue = gh_json(["issue", "view", str(number), "--repo", repo, "--json", "state,body,comments"])
            marked = [owner.removeprefix(orca.CHAT_PREFIX) for record in [issue, *issue["comments"]]
                      for owner in owner_references(record.get("body")) if owner.startswith(orca.CHAT_PREFIX)]
            if marked or not settings.status.close_ok or issue["state"] != "OPEN":
                return False, marked
            latest = next((comment for comment in reversed(issue["comments"])
                           if watch.signer(comment["body"], settings) == settings.roles.designer), None)
            return latest is not None and watch.clears_ticket(latest["body"], settings), []
        except (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.SubprocessError) as exc:
            print(f"ding: ready-to-close lookup failed for #{number}: {exc}", file=sys.stderr)
            return False, []

    from concurrent.futures import ThreadPoolExecutor

    ready = set()
    with ThreadPoolExecutor(max_workers=4) as pool:
        for number, (ok, marked) in zip(numbers, pool.map(cleared, numbers)):
            if ok:
                ready.add(number)
            if bindings is not None:
                for thread in marked:
                    bindings.setdefault(thread, number)
    return ready


def process_snapshot(proc: Path = Path("/proc")) -> dict[int, dict]:
    if proc == Path("/proc") and not proc.is_dir():
        return {}
    try:
        uptime = float((proc / "uptime").read_text().split()[0])
        ticks = os.sysconf("SC_CLK_TCK")
        directories = list(proc.iterdir())
        if not math.isfinite(uptime) or uptime < 0 or ticks <= 0:
            raise ValueError("invalid process clock")
    except (OSError, ValueError, IndexError) as exc:
        print(f"ding: local process audit unavailable ({proc}): {exc}", file=sys.stderr)
        return {}
    processes = {}
    my_uid = os.geteuid()
    for directory in directories:
        if not directory.name.isdecimal():
            continue
        try:
            uid = directory.stat().st_uid
            fields = (directory / "stat").read_text().rsplit(")", 1)[1].split()
            if uid != my_uid:
                processes[int(directory.name)] = {
                    "pid": int(directory.name), "ppid": int(fields[1]), "state": fields[0],
                    "age": 0, "cpu": 0, "argv": [], "uid": uid,
                }
                continue
            age = uptime - int(fields[19]) / ticks
            cpu = (int(fields[11]) + int(fields[12])) / ticks / age * 100 if age > 0 else 0
            raw = (directory / "cmdline").read_bytes()
            parts = raw.split(b"\0") if raw else []
            if parts and parts[-1] == b"":
                parts.pop()
            argv = [part.decode("utf-8", errors="replace") for part in parts]
            current = (directory / "stat").read_text().rsplit(")", 1)[1].split()
            if int(current[19]) != int(fields[19]):
                continue
            processes[int(directory.name)] = {
                "pid": int(directory.name), "ppid": int(fields[1]), "state": current[0],
                "age": age, "cpu": cpu, "argv": argv, "uid": uid,
            }
        except (OSError, ValueError, IndexError, ArithmeticError):
            continue
    return processes


def process_command(argv: list[str]) -> tuple[str, list[str]]:
    if not argv:
        return "", []
    executable = Path(argv[0]).name
    if re.fullmatch(r"(?:python|pypy)(?:\d+(?:\.\d+)*)?", executable):
        index = 1
        while index < len(argv):
            value = argv[index]
            if value == "--":
                index += 1
                break
            if not value.startswith("-"):
                break
            if value == "-" or value.startswith("--"):
                return argv[0], []
            for offset, option in enumerate(value[1:], 2):
                if option == "c":
                    return argv[0], []
                if option == "m":
                    if value[offset:]:
                        return value[offset:], argv[index + 1:]
                    return (argv[index + 1], argv[index + 2:]) if index + 1 < len(argv) else (argv[0], [])
                if option in {"W", "X"}:
                    if not value[offset:]:
                        index += 1
                    break
                if option not in "bBdEiIOPqRsSuvx":
                    return argv[0], []
            index += 1
        if index < len(argv):
            return argv[index], argv[index + 1:]
    elif executable in {"node", "nodejs"}:
        index = 1
        while index < len(argv) and argv[index].startswith("-"):
            value = argv[index]
            if value == "--":
                index += 1
                break
            if (value.split("=", 1)[0] in {"--eval", "--print"}
                    or value.startswith(("-e", "-p"))):
                return argv[0], []
            if value in {"-r", "--require", "--loader", "--import", "--title"}:
                index += 2
            elif (value.startswith("-r") or value.split("=", 1)[0] in {
                    "--require", "--loader", "--import", "--title", "--inspect", "--inspect-brk"}
                  or value in {"--enable-source-maps", "--no-warnings", "--trace-warnings"}):
                index += 1
            else:
                return argv[0], []
        if index < len(argv):
            return argv[index], argv[index + 1:]
    return argv[0], argv[1:]


def is_run_wrapper(argv: list[str]) -> bool:
    program, arguments = process_command(argv)
    return Path(program).name in {"ding", "ding.py", "codex-session"} and bool(arguments) and arguments[0] == "run"


def infrastructure_process(argv: list[str]) -> bool:
    program, arguments = process_command(argv)
    name = Path(program).name
    if name == "ssh":
        forwarding = False
        no_session = False
        destination = False
        index = 0
        while index < len(arguments):
            value = arguments[index]
            if value == "--":
                return ((no_session and (destination or index + 1 < len(arguments)))
                        or forwarding and index + (1 if destination else 2) == len(arguments))
            if not value.startswith("-") or value == "-":
                if destination:
                    return no_session
                destination = True
                index += 1
                continue
            for offset, option in enumerate(value[1:], 2):
                if option == "N":
                    no_session = True
                elif option in "BbcDEeFIiJLlmOopPQRSWw":
                    forwarding |= option in "DLRW"
                    if not value[offset:]:
                        index += 1
                        if index == len(arguments):
                            return False
                    break
                elif option not in "46AaCfGgKkMNnqsTtVvXxYy":
                    return False
            index += 1
        return (no_session or forwarding) and destination
    return (name.startswith("tmux:") or name in {
        "tmux", "sshd", "autossh", "cloudflared", "codex", "codex.js", "codex.py",
        "claude", "claude.js", "agy", "language_server", "code", "code-server", "vscode-server", "server-main.js",
        "vim", "nvim", "emacs", "zed", "sublime_text", "idea", "pycharm",
        "clangd", "gopls", "rust-analyzer", "pylsp", "pyright", "pyright-langserver",
        "pyright-langserver.js", "tsserver", "tsserver.js", "typescript-language-server",
        "eslintServer.js", "vscode-json-languageserver", "yaml-language-server",
    } or bool(re.fullmatch(r"codex-[A-Za-z0-9_-]+", name))
        or (name == "cli.js" and "claude-code" in Path(program).parts)
        or bool({".vscode-server", ".vscode-remote", ".antigravity-hub-server"}.intersection(Path(program).parts)))


def tmux_panes() -> dict[int, dict]:
    tmux = shutil.which("tmux")
    if tmux is None:
        return {}
    try:
        result = subprocess.run([tmux, "list-panes", "-a", "-F",
                                 "#{pane_pid}\t#{pane_id}\t#{session_name}\t#{window_name}"],
                                capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return {}
    panes = {}
    if result.returncode == 0:
        for line in result.stdout.splitlines():
            fields = line.split("\t")
            if len(fields) == 4 and fields[0].isdecimal():
                panes[int(fields[0])] = {"pane_id": fields[1], "session": fields[2], "window": fields[3]}
    return panes


def interactive_shell(argv: list[str]) -> bool:
    if not argv or Path(argv[0]).name.lstrip("-") not in SHELL_PROGRAMS:
        return False
    arguments = iter(argv[1:])
    for value in arguments:
        if value == "--":
            return next(arguments, None) is None
        if value in {"--rcfile", "--init-file"}:
            next(arguments, None)
        elif not value.startswith(("-", "+")) or value == "-":
            return False
        elif not value.startswith("--"):
            for offset, option in enumerate(value[1:], 2):
                if option == "c" and value.startswith("-"):
                    return False
                if option in "oO":
                    if not value[offset:]:
                        next(arguments, None)
                    break
    return True


def unwrapped_processes(processes: dict[int, dict], panes: dict[int, dict], *,
                        min_age: float, min_cpu: float, proc: Path = Path("/proc")) -> list[dict]:
    pane_ids = {pane["pane_id"]: pane for pane in panes.values()}
    wrapper_parents, other_parents = set(), set()
    for child in processes.values():
        if child["state"] not in {"Z", "X", "x"}:
            parents = wrapper_parents if is_run_wrapper(child["argv"]) else other_parents
            parents.add(child["ppid"])
    wrapper_only_parents = wrapper_parents - other_parents
    findings = []
    pane_findings = {}
    for pid, process in sorted(processes.items()):
        if (process["uid"] != os.geteuid() or process["state"] in {"Z", "X", "x"} or not process["argv"]
                or process["age"] <= 0
                or infrastructure_process(process["argv"])):
            continue
        ancestors, seen, current, wrapped, complete = [], set(), pid, False, False
        pane = None
        pane_chain = []
        while current and current not in seen:
            seen.add(current)
            ancestor = processes.get(current)
            if ancestor is None:
                break
            ancestors.append(current)
            if is_run_wrapper(ancestor["argv"]):
                wrapped = True
                break
            if pane is None and current in panes:
                pane = panes[current]
                pane_chain = ancestors.copy()
            if current == 1 or ancestor["ppid"] == 0:
                complete = True
                break
            current = ancestor["ppid"]
        if wrapped or not complete:
            continue
        fallback = pane is None
        if pane is None:
            for offset, ancestor_pid in enumerate(ancestors):
                try:
                    environment = (proc / str(ancestor_pid) / "environ").read_bytes().split(b"\0")
                except OSError:
                    continue
                pane_id = next((value[len(b"TMUX_PANE="):].decode("utf-8", errors="replace")
                                for value in environment if value.startswith(b"TMUX_PANE=")), None)
                if pane_id in pane_ids:
                    if pane is None or pane["pane_id"] == pane_id:
                        pane = pane_ids[pane_id]
                        pane_chain = ancestors[:offset + 1]
        if pane is not None:
            if pane["session"] == "ssh_tunnel":
                continue
            for depth, ancestor_pid in enumerate(reversed(pane_chain)):
                candidate = processes[ancestor_pid]
                if (not candidate["argv"] or interactive_shell(candidate["argv"])
                        or (ancestor_pid in wrapper_only_parents
                            and Path(candidate["argv"][0]).name.lstrip("-") in SHELL_PROGRAMS)
                        or infrastructure_process(candidate["argv"])):
                    continue
                process = candidate
                break
            else:
                continue
            if (process["uid"] != os.geteuid() or process["state"] in {"Z", "X", "x"}
                    or process["age"] <= 0 or process["age"] < min_age):
                continue
            rank = (fallback, depth, process["pid"])
            previous = pane_findings.get(pane["pane_id"])
            if previous is None or rank < previous[0]:
                pane_findings[pane["pane_id"]] = (rank, {**process, "session": pane["session"],
                                                       "window": pane["window"]})
        elif process["age"] >= min_age and process["cpu"] >= min_cpu:
            findings.append({**process, "session": "", "window": ""})
    findings.extend(row for _, row in pane_findings.values())
    return sorted(findings, key=lambda row: row["pid"])


def unwrapped_tasks(*, min_age: float = 600, min_cpu: float = 10) -> list[dict]:
    return unwrapped_processes(process_snapshot(), tmux_panes(), min_age=min_age, min_cpu=min_cpu)


def show_unwrapped(findings: list[dict]) -> None:
    if not findings:
        return
    print("\nUNWRAPPED_PID\tCPU%\tAGE_SECONDS\tTMUX_SESSION\tTMUX_WINDOW\tCOMMAND")
    for process in findings:
        cells = [str(process["pid"]), f"{process['cpu']:.1f}", f"{process['age']:.0f}",
                 process["session"], process["window"], shlex.join(process["argv"])]
        print("\t".join(display_cell(cell) for cell in cells))


def positive_number(value: str) -> float:
    try:
        number = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a finite positive number") from exc
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError("must be a finite positive number")
    return number


def nonnegative_number(value: str) -> float:
    try:
        number = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a finite nonnegative number") from exc
    if not math.isfinite(number) or number < 0:
        raise argparse.ArgumentTypeError("must be a finite nonnegative number")
    return number


CLAUDE_BOARD_HOURS = 24  # a Claude Code session without a waiter stays on the board this long after its last activity


def standing_holder_ids() -> set[str]:
    """Session ids currently holding a standing role in any repository on this host, so `board --all` hides them too."""
    try:
        from dkitchen import roles
        return roles.all_holder_ids()
    except (OSError, ValueError):
        return set()


def claude_rows(roots: list[Path], *, all_threads: bool, include_head: bool = True) -> list[tuple[list[str], str]]:
    """Board rows, each with its claimed ticket, for executor inbox sessions: waiting now, or active within a day.

    Pure standing role holders (no claimed ticket) are listed by `ding role`, not on the executor board.
    """
    from dkitchen import agy
    rows = []
    cutoff = time.time_ns() - CLAUDE_BOARD_HOURS * 3600e9
    standing_ids = standing_holder_ids()
    cwds = None if all_threads else {str(root) for root in roots}
    for entry in inbox.sessions(cwds=cwds, since=cutoff / 1e9):
        cwd = entry.get("cwd")
        if not isinstance(cwd, str) or not os.path.isabs(cwd):
            continue
        if entry["id"] in standing_ids and not entry.get("ticket"):
            continue
        if not (entry["listening"] or entry["last_activity_ns"] >= cutoff):
            continue
        if not (all_threads or any(Path(cwd).resolve().is_relative_to(root) for root in roots)):
            continue
        kind = entry.get("kind") if entry.get("kind") in inbox.PREFIXES else "claude"
        session_target = inbox.target(entry["id"], kind)
        display_name = entry.get("title") or session_target
        status_type = inbox.status(entry)["type"]
        if kind == "agy":
            conv = agy.get_conversation(session_target)
            if conv is not None:
                if agy.conversation_archived(conv) and not all_threads:
                    continue
                display_name = agy.conversation_title(conv) or display_name
                if agy.conversation_run_state(conv) == "RUN_STATE_RUNNING":
                    status_type = "active"
        reply = inbox.entry_last_reply(entry) if include_head else ""
        rows.append(([display_name, cwd, status_type, session_target,
                      " ".join(reply_head(reply).splitlines()) if reply else ""], entry.get("ticket") or ""))
    return rows


def _board_tickets(rows, tickets, settings, all_threads, no_issue_lookup, bindings):
    """Resolve the transport before asking a shared server for a reply."""
    repo = settings.repository() if any(field == "repo" for _, field, _, _ in
                                        string.Formatter().parse(settings.sessions.name)) else ""
    mapping, unmatched, named = {}, [], set()
    for name, cwd, _, thread_id, _ in rows:
        in_repo = not all_threads or Path(cwd).resolve().is_relative_to(settings.root.resolve())
        number = settings.sessions.issue_number(name, repo) if in_repo else None
        ticket = re.fullmatch(r".+#([1-9][0-9]*)", tickets.get(thread_id) or "")
        if number is None and ticket and in_repo:
            number = int(ticket[1])
        if number is None:
            unmatched.append(thread_id)
        else:
            mapping[thread_id] = {number}
            if thread_id not in tickets:
                named.add(number)
    if unmatched and not no_issue_lookup:
        fallback = issue_map()
        mapping.update({thread_id: fallback.get(thread_id, set()) for thread_id in unmatched})
        for owner, numbers in fallback.items():
            if owner.startswith(orca.CHAT_PREFIX):
                thread = owner.removeprefix(orca.CHAT_PREFIX)
                bindings.setdefault(thread, min(numbers))
    ready = set() if no_issue_lookup else ready_to_close(mapping, settings, named=named, bindings=bindings)
    return mapping, ready


def show_board(path: str | None, *, all_threads: bool = False, status: tuple[str, ...] | None = None,
               no_issue_lookup: bool = False, include_head: bool = True) -> None:
    settings = None
    config_error = None
    if all_threads:
        roots = []
    elif repository_roots is _DEFAULT_REPOSITORY_ROOTS:
        roots, settings, config_error = _repository_roots_and_config(load_outside_git=True)
    else:
        roots = repository_roots()
    runs = latest_runs()
    reserved = {path.stem for path in orca.executor_paths()}
    bindings = {}
    if settings is None:
        if config_error is not None:
            raise config_error
        from dkitchen import config
        settings = config.load()
    if reserved:
        kitchen = settings.repo if no_issue_lookup else settings.kitchen_repo()
        bindings = {thread: number for repo, number, thread in orca.executor_keys() if repo == kitchen}
    claude = claude_rows(roots, all_threads=all_threads, include_head=include_head)
    tickets = {row[3]: ticket for row, ticket in claude}
    try:
        server_path = socket_path(path)
    except (OSError, ValueError) as exc:
        if not runs and not claude and not bindings:
            raise
        print(f"ding: App Server unavailable: {exc}", file=sys.stderr)
        server_path = None
    try:
        with ExitStack() as stack:
            call = stack.enter_context(app_server(server_path)) if server_path else None
            threads = (list_threads(call) if all_threads else board_threads(call, roots, reserved)) if call else []
            threads = [thread for thread in threads if thread["id"] not in reserved]
            known = {thread["id"] for thread in threads} | set(tickets) | reserved
            for thread_id, run in runs.items():
                if thread_id in known or thread_id.startswith(orca.CHAT_PREFIX):
                    continue
                thread = {"id": thread_id, "name": thread_id, "cwd": run["cwd"],
                          "status": {"type": "unavailable"}}
                if inbox.is_target(thread_id):
                    # A Claude Code session: App Server knows nothing about it.
                    thread["status"]["type"] = "waiting" if inbox.listener(thread_id) is not None else "no-waiter"
                elif thread_id.startswith(orca.PREFIX):
                    thread["status"]["type"] = "orca-bot"
                elif call:
                    try:
                        thread = thread_metadata(call("thread/read", {"threadId": thread_id, "includeTurns": False}).get("thread"))
                        if thread["id"] != thread_id:
                            raise ValueError("App Server returned a different thread ID.")
                    except (AppServerError, OSError) as exc:
                        print(f"ding: run session metadata unavailable ({thread_id}): {exc}", file=sys.stderr)
                if all_threads or any(Path(thread["cwd"]).resolve().is_relative_to(root) for root in roots):
                    threads.append(thread)
            rows = [[thread["name"], thread["cwd"], thread["status"]["type"], thread["id"], ""]
                    for thread in threads]
            rows += [row for row, _ in claude]
            mapping, ready = _board_tickets(rows, tickets, settings, all_threads, no_issue_lookup, bindings)
            for row in rows:
                thread_id = row[3]
                if (not include_head or not call or thread_id in bindings or inbox.is_target(thread_id)
                        or thread_id.startswith(orca.PREFIX)):
                    continue
                try:
                    row[4] = " ".join(reply_head(read_reply(call, thread_id)).splitlines())
                except NoFinalReply:
                    pass
                except (AppServerError, OSError) as exc:
                    if thread_id not in runs:
                        raise
                    print(f"ding: run session reply unavailable ({thread_id}): {exc}", file=sys.stderr)
    except (AppServerUnavailable, OSError) as exc:
        if not runs and not claude and not bindings:
            raise
        print(f"ding: App Server unavailable: {exc}", file=sys.stderr)
        rows = [[thread_id, run["cwd"], "unavailable", thread_id, ""]
                for thread_id, run in runs.items()
                if thread_id not in tickets and thread_id not in reserved and not thread_id.startswith(orca.CHAT_PREFIX)
                and (all_threads or any(Path(run["cwd"]).resolve().is_relative_to(root) for root in roots))]
        rows += [row for row, _ in claude]
        mapping, ready = _board_tickets(rows, tickets, settings, all_threads, no_issue_lookup, bindings)
    if bindings:
        kitchen = settings.repo if no_issue_lookup else settings.kitchen_repo()
        rows = [row for row in rows if row[3] not in bindings]
        deadline = time.monotonic() + 3
        for thread, number in bindings.items():
            chat = orca.executor_status(kitchen, number, thread, deadline=deadline)
            head = reply_head(chat.reply) if include_head and chat.state == "done" and chat.reply else ""
            rows.append([f"Orca: {chat.name}", chat.cwd, chat.state, thread, " ".join(head.splitlines())])
            mapping[thread] = {number}
    native = {thread: issues for thread, issues in mapping.items() if thread not in bindings}
    heads = executor_comment_heads(native, status) if status and include_head else {}
    ready.difference_update(bindings.values())
    shown = any("progress" in run for run in runs.values())
    print("NAME\tCWD\tSTATUS\tISSUE\tHEAD\tRUN" + ("\tPROGRESS" if shown else ""))
    for name, cwd, status, thread_id, head in rows:
        issue = ",".join(f"#{number}" + (" (ready to close)" if number in ready else "")
                         for number in sorted(mapping.get(thread_id, set())))
        state = run_state(runs[thread_id]) if thread_id in runs else ""
        cells = [name, cwd, status, issue, heads.get(thread_id, head), state]
        if shown:
            cells.append(progress_summary(runs[thread_id]["progress"]) if "progress" in runs.get(thread_id, {}) else "")
        print("\t".join(display_cell(cell) for cell in cells))


def daemon_socket() -> str | None:
    """Older Codex CLIs have no daemon version command."""
    try:
        result = subprocess.run(["codex", "app-server", "daemon", "version"], timeout=3,
                                stdin=subprocess.DEVNULL, capture_output=True, check=True)
        info = json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if not isinstance(info, dict) or info.get("status") != "running":
        return None
    path = info.get("socketPath")
    if not isinstance(path, str) or not os.path.isabs(path) or "\0" in path:
        return None
    # The control socket is often a symlink to one of the scanned endpoints.
    return os.path.realpath(path)


def socket_path(explicit: str | None) -> str:
    return explicit or daemon_socket() or discover_socket(SOCKET_DIRECTORY)


def socket_candidates(explicit: str | None) -> list[str]:
    return routing_sockets(explicit)[1]


def routing_sockets(explicit: str | None) -> tuple[str | None, list[str]]:
    if explicit:
        return None, [explicit]
    primary = daemon_socket()
    if primary:
        # Other daemons can share the same session store. Keep them for ownership checks.
        paths = [primary]
        for peer in sorted(SOCKET_DIRECTORY.glob("*")):
            path = os.path.realpath(peer)
            if path not in paths and peer.is_socket() and _socket_alive(peer):
                paths.append(path)
        return primary, paths
    try:
        return None, [discover_socket(SOCKET_DIRECTORY)]
    except MultipleSocketsError as exc:
        return None, exc.sockets


def _private_desktop_socket(path: str, primary: str | None, error: Exception) -> bool:
    return (primary is not None and path != primary and Path(path).match("desktop-*.sock")
            and isinstance(error, AppServerUnauthorized))


def _format_socket_thread(sock: str, thread: dict) -> str:
    status = thread.get("status", {}).get("type", "unknown")
    return f"  {sock}: {display_cell(thread['name'])} ({thread['id']}) [{status}] {display_cell(thread['cwd'])}"


def _format_probed_sockets(sockets: list[str], errors: list[tuple[str, str]]) -> str:
    error_by_socket = dict(errors)
    lines = []
    for sock in sockets:
        detail = f" (probe failed: {error_by_socket[sock]})" if sock in error_by_socket else ""
        lines.append(f"  {sock}{detail}")
    return "\n".join(lines)


def _unique_socket_match(matches: list[tuple[str, dict]]) -> tuple[str, dict] | None:
    """Return the unique (socket, thread) match, or None when zero or ambiguous.

    When multiple live daemons share a Codex session store, the same thread UUID appears as
    loaded (idle/active) on its owning daemon and notLoaded on peers; route only if exactly
    one daemon has that single UUID loaded and every other matching daemon reports notLoaded.
    Distinct UUIDs, unexpected statuses, or multiple loaded/unloaded matches are refused.
    """
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1 and len({thread["id"] for _, thread in matches}) == 1:
        loaded = [(sock, thread) for sock, thread in matches if thread["status"]["type"] in {"idle", "active"}]
        unloaded = [(sock, thread) for sock, thread in matches if thread["status"]["type"] == "notLoaded"]
        if len(loaded) == 1 and len(loaded) + len(unloaded) == len(matches):
            return loaded[0]
    return None


def _resolve_target_across_sockets(target: str | None, sockets: list[str], primary: str | None) -> str:
    socket_matches: list[tuple[str, dict]] = []
    all_threads: list[tuple[str, dict]] = []
    errors: list[tuple[str, str]] = []
    for sock in sockets:
        try:
            with app_server(sock) as call:
                threads = list_threads(call)
        except (OSError, ValueError) as exc:
            if not _private_desktop_socket(sock, primary, exc):
                errors.append((sock, str(exc) or type(exc).__name__))
            continue
        for thread in threads:
            all_threads.append((sock, thread))
            if display_cell(thread["name"]) == target:
                socket_matches.append((sock, thread))
    if errors:
        probed = _format_probed_sockets(sockets, errors)
        detail = ("\nMatches found on reachable sockets:\n"
                  + "\n".join(_format_socket_thread(sock, thread) for sock, thread in socket_matches)
                  if socket_matches else "")
        raise ValueError(
            f"Could not probe all {len(sockets)} live App Server sockets for session {target!r}; "
            f"refusing to route on partial results (pass --socket to pick one).\n"
            f"Probed sockets:\n{probed}{detail}"
        )
    chosen = _unique_socket_match(socket_matches)
    if chosen is not None:
        return chosen[1]["id"]
    if len(socket_matches) > 1:
        listing = "\n".join(_format_socket_thread(sock, thread) for sock, thread in socket_matches)
        hint = ("pass --socket or specify a session UUID"
                if len({sock for sock, _ in socket_matches}) > 1 else "specify a session UUID")
        raise ValueError(
            f"Found {len(socket_matches)} matches for session {target!r} across live App Server sockets; "
            f"{hint}:\n{listing}"
        )
    probed = _format_probed_sockets(sockets, errors)
    shown = all_threads[:MAX_TARGET_CANDIDATES]
    candidates_listing = "\n".join(_format_socket_thread(sock, thread) for sock, thread in shown) or "  none"
    if len(all_threads) > MAX_TARGET_CANDIDATES:
        candidates_listing += (f"\n  ... and {len(all_threads) - MAX_TARGET_CANDIDATES} more "
                               "(run 'ding board --all' to list all sessions)")
    raise ValueError(
        f"Found 0 sessions named {target!r} across {len(sockets)} live App Server sockets.\n"
        f"Probed sockets:\n{probed}\nCandidates:\n{candidates_listing}"
    )


def socket_for_thread(thread_id: str, explicit: str | None) -> str:
    if is_orca_executor(thread_id):
        raise ValueError("Orca executors are read-only. Use status, info or read with the ticket number.")
    primary, sockets = routing_sockets(explicit)
    if len(sockets) == 1:
        return sockets[0]
    matches: list[tuple[str, dict]] = []
    errors: list[tuple[str, str]] = []
    for sock in sockets:
        try:
            with app_server(sock) as call:
                try:
                    result = call("thread/read", {"threadId": thread_id, "includeTurns": False})
                except AppServerError:
                    continue
                thread = thread_metadata(result.get("thread"))
                if thread["id"] == thread_id:
                    matches.append((sock, thread))
        except (OSError, ValueError) as exc:
            if not _private_desktop_socket(sock, primary, exc):
                errors.append((sock, str(exc) or type(exc).__name__))
    if errors:
        probed = _format_probed_sockets(sockets, errors)
        detail = ("\nMatches found on reachable sockets:\n"
                  + "\n".join(_format_socket_thread(sock, thread) for sock, thread in matches)
                  if matches else "")
        raise ValueError(
            f"Could not probe all {len(sockets)} live App Server sockets for session {thread_id}; "
            f"refusing to route on partial results (pass --socket to pick one).\n"
            f"Probed sockets:\n{probed}{detail}"
        )
    chosen = _unique_socket_match(matches)
    if chosen is not None:
        return chosen[0]
    if len(matches) > 1:
        listing = "\n".join(_format_socket_thread(sock, thread) for sock, thread in matches)
        raise ValueError(
            f"Session {thread_id} matched {len(matches)} live App Server sockets; "
            f"pass --socket to pick one:\n{listing}"
        )
    probed = _format_probed_sockets(sockets, errors)
    raise ValueError(
        f"Session {thread_id} was not found on any live App Server socket. "
        f"Probed sockets:\n{probed}"
    )


def same_message(inputs: object, message: str) -> bool:
    return (isinstance(inputs, list) and len(inputs) == 1 and isinstance(inputs[0], dict)
            and inputs[0].get("type") == "text" and inputs[0].get("text") == message
            and inputs[0].get("text_elements", []) == [])


def message_turn(turn: object, client_id: str, message: str) -> dict | None:
    if (not isinstance(turn, dict) or not isinstance(turn.get("id"), str) or not turn["id"]
            or not isinstance(turn.get("status"), str)
            or turn.get("status") not in {"inProgress", "completed", "interrupted", "failed"}
            or not isinstance(turn.get("items"), list)):
        raise ValueError("Malformed App Server turn.")
    for item in turn["items"]:
        if not isinstance(item, dict):
            raise ValueError("Malformed App Server item.")
        if item.get("type") == "userMessage" and item.get("clientId") == client_id:
            if not same_message(item.get("content"), message):
                raise ValueError("App Server returned different message content.")
            return turn
    return None


def started_message(call, thread_id: str, client_id: str, message: str,
                    *, after_turn_id: str | None = None) -> dict | None:
    cursor = None
    seen = set()
    while True:
        params = {"threadId": thread_id, "limit": 100, "sortDirection": "desc", "itemsView": "full"}
        if cursor is not None:
            params["cursor"] = cursor
        page = call("thread/turns/list", params)
        if not isinstance(page.get("data"), list):
            raise ValueError("Malformed App Server turns page.")
        for turn in page["data"]:
            found = message_turn(turn, client_id, message)
            if found is not None:
                return found
            if turn["id"] == after_turn_id:
                return None
        cursor = page.get("nextCursor")
        if cursor is None:
            return None
        if not isinstance(cursor, str) or not cursor or cursor in seen:
            raise ValueError("Malformed App Server pagination cursor.")
        seen.add(cursor)


def delivery_thread(call, thread_id: str, *, resume: bool = False) -> dict:
    params = {"threadId": thread_id, **({"excludeTurns": True} if resume else {"includeTurns": False})}
    result = call("thread/resume" if resume else "thread/read", params)
    thread = result.get("thread")
    if not isinstance(thread, dict) or thread.get("id") != thread_id:
        raise ValueError("App Server returned a different thread ID.")
    return thread


def delivery_status(call, thread_id: str, *, resume: bool = False) -> dict:
    status = delivery_thread(call, thread_id, resume=resume).get("status")
    if (not isinstance(status, dict) or not isinstance(status.get("type"), str)
            or status["type"] not in {"notLoaded", "idle", "active"}):
        raise ValueError("App Server session is not in a deliverable state.")
    if resume and status["type"] == "notLoaded":
        raise ValueError("App Server did not load the session.")
    return status


def active_turn(call, thread_id: str) -> str | None:
    """The ID of the session's turn in progress, or None."""
    page = call("thread/turns/list", {"threadId": thread_id, "limit": 1, "sortDirection": "desc",
                                      "itemsView": "notLoaded"})
    turns = page.get("data")
    if not isinstance(turns, list) or (turns and not isinstance(turns[0], dict)):
        raise ValueError("Malformed App Server turns page.")
    if turns and turns[0].get("status") == "inProgress" and isinstance(turns[0].get("id"), str) and turns[0]["id"]:
        return turns[0]["id"]
    return None


def deliver_message(thread_id: str, message: str, path: str, client_id: str,
                    *, timeout: float = 60, steer: bool = False, interrupt: bool = False) -> dict:
    """Start the message as a new turn, or queue it behind the turn in progress.

    interrupt first stops the turn in progress; steer inserts the message into it instead of queueing,
    and falls back to the queue when the turn ends before the insertion lands.
    """
    result = {"outcome": "failed", "status": None, "error": None,
              "queued_submission_id": None, "turn_id": None, "turn_status": None}
    deadline = time.monotonic() + timeout
    mutation = None
    baseline = None
    inputs = [{"type": "text", "text": message}]

    def reconcile(call):
        # Auto-start can remove the submission before its turn is visible.
        found = started_message(call, thread_id, client_id, message, after_turn_id=baseline)
        for delay in (0.05, 0.2):
            if found or not result["queued_submission_id"]:
                break
            if deadline - time.monotonic() <= delay:
                break
            time.sleep(delay)
            found = started_message(call, thread_id, client_id, message, after_turn_id=baseline)
        return found

    def confirm(turn):
        result.update(outcome="steered" if mutation == "steer" else "started",
                      turn_id=turn["id"], turn_status=turn["status"])
        if result["error"] is not None:
            # Found in history after an error (e.g. Codex started the queued message first): delivered once.
            result["recovered_error"], result["error"] = result["error"], None
        return result

    try:
        with app_server(path, deadline=deadline) as call:
            result["status"] = delivery_status(call, thread_id)
            if result["status"]["type"] == "notLoaded":
                result["status"] = delivery_status(call, thread_id, resume=True)
            if interrupt and result["status"]["type"] == "active":
                turn_id = active_turn(call, thread_id)
                if turn_id is not None:
                    call("turn/interrupt", {"threadId": thread_id, "turnId": turn_id})
                    result["interrupted_turn_id"] = turn_id
                    while result["status"]["type"] == "active" and time.monotonic() < deadline:
                        time.sleep(min(1, max(0, deadline - time.monotonic())))
                        result["status"] = delivery_status(call, thread_id)
            if steer and result["status"]["type"] == "active":
                turn_id = active_turn(call, thread_id)
                if turn_id is not None:
                    mutation = "steer"
                    result["outcome"] = "unknown"
                    try:
                        steered = call("turn/steer", {"threadId": thread_id, "expectedTurnId": turn_id,
                                                      "clientUserMessageId": client_id, "input": inputs})
                    except AppServerError as exc:
                        # The turn ended or changed first; nothing was inserted, so queue instead.
                        mutation, result["outcome"], result["steer_error"] = None, "failed", str(exc)
                        result["status"] = delivery_status(call, thread_id)
                    else:
                        if steered.get("turnId") != turn_id:
                            raise ValueError("App Server steered a different turn.")
                        result.update(outcome="steered", turn_id=turn_id, turn_status="inProgress")
                        return result
            if result["status"]["type"] == "idle":
                page = call("thread/turns/list", {
                    "threadId": thread_id, "limit": 1, "sortDirection": "desc", "itemsView": "full",
                })
                if not isinstance(page.get("data"), list):
                    raise ValueError("Malformed App Server turns page.")
                if page["data"]:
                    message_turn(page["data"][0], client_id, message)
                    baseline = page["data"][0]["id"]
            mutation = "add"
            result["outcome"] = "unknown"
            submission = call("thread/queue/add", {
                "threadId": thread_id, "clientUserMessageId": client_id, "input": inputs,
            }).get("queuedSubmission")
            if (not isinstance(submission, dict) or not isinstance(submission.get("id"), str)
                    or not submission["id"] or submission.get("clientUserMessageId") != client_id
                    or not same_message(submission.get("input"), message)):
                raise ValueError("Malformed App Server queued submission.")
            result.update(outcome="queued", queued_submission_id=submission["id"])
            if result["status"]["type"] == "active":
                result["outcome"] = "queued_behind_active"
                return result
            while time.monotonic() < deadline:
                found = started_message(call, thread_id, client_id, message, after_turn_id=baseline)
                if found is not None:
                    return confirm(found)
                result["status"] = delivery_status(call, thread_id)
                if result["status"]["type"] == "active" and mutation == "add":
                    # Our own submission may have made the idle thread active.
                    if message_queued(call, thread_id, client_id, message):
                        result["outcome"] = "queued_behind_active"
                        return result
                    found = reconcile(call)
                    if found is not None:
                        return confirm(found)
                    result["outcome"] = "accepted"
                    return result
                if result["status"]["type"] == "idle" and mutation == "add":
                    mutation = "start"
                    result["outcome"] = "unknown"
                    turn = call("thread/queue/start", {
                        "threadId": thread_id, "queuedSubmissionId": submission["id"],
                    }).get("turn")
                    found = message_turn(turn, client_id, message)
                    if found is not None:
                        return confirm(found)
                time.sleep(min(1, max(0, deadline - time.monotonic())))
    except (OSError, ValueError, RuntimeError, KeyboardInterrupt) as exc:
        result["error"] = str(exc) or type(exc).__name__
        if isinstance(exc, AppServerError):
            result["outcome"] = "queued" if result["queued_submission_id"] is not None else "failed"
        elif mutation is not None:
            result["outcome"] = "unknown"
        if mutation is not None and not isinstance(exc, KeyboardInterrupt) and time.monotonic() < deadline:
            try:
                # A lost acknowledgement cannot be retried safely on the same connection.
                with app_server(path, deadline=deadline) as call:
                    found = reconcile(call)
                    if found is not None:
                        return confirm(found)
            except (OSError, ValueError, RuntimeError, KeyboardInterrupt):
                pass
    if result["outcome"] in {"queued", "unknown"} and result["error"] is None:
        result["error"] = "Timed out confirming message execution."
    return result


def message_text(message: str | None, message_file: str | None, sender: str | None) -> str:
    if message_file is not None:
        with Path(message_file).open(encoding="utf-8", newline="") as handle:
            message = handle.read()
    elif message == "-":
        message = sys.stdin.read()
    if sender is not None:
        if not sender.strip() or "\n" in sender or "\r" in sender:
            raise ValueError("--from must be a non-empty single line.")
        message = f"[from {sender}]\n{message}"
    return message


def route_pin(value: dict) -> str:
    import hashlib
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def dispatch_path(repo: str, number: int) -> Path:
    if not re.fullmatch(ISSUE_REPOSITORY, repo) or any(s in (".", "..") for s in repo.split("/")):
        raise ValueError("Invalid dispatch repository")
    return run_registry().parent / "orca" / "dispatch" / repo.lower() / f"{number}.json"


def dispatch_lock(repo: str, number: int):
    return writer(dispatch_path(repo, number).with_suffix(".lock"), blocking=True)


def save_dispatch(path: Path, row: dict) -> None:
    """A separate lock file survives replacement of the durable intent or binding."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid4()}.tmp")
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as handle:
        json.dump(row, handle, sort_keys=True)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)
    _fsync_directory(path.parent)


def dispatch_record(repo: str, number: int) -> dict | None:
    path = dispatch_path(repo, number)
    try:
        row = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=orca._unique_fields)
    except FileNotFoundError:
        return None
    if (not isinstance(row, dict) or row.get("ticket") != number or row.get("repo") != repo
            or not isinstance(row.get("phase"), str)):
        raise ValueError("Invalid Orca dispatch record")
    if row["phase"] == "claimed" and "dispatch_id" in row:
        address = orca._executor_record(orca.executor_path(row.get("thread_id") or ""), probe=True)
        if address and "previous_dispatches" in address:
            return _dispatch_with_current_route(row, address)
    return row


def _dispatch_with_current_route(original: dict, address: dict) -> dict:
    history = address.get("previous_dispatches")
    if (not isinstance(history, list) or not history or address.get("mode") != "structured"
            or not orca._identifier(address.get("resource_id"))
            or any(not isinstance(entry, dict) or set(entry) != set(orca.ROUTE_FIELDS)
                   or not all(orca._identifier(value) for value in entry.values()) for entry in history)
            or any(history[0][key] != original.get(key) for key in orca.ROUTE_FIELDS)
            or not all(orca._identifier(address.get(key)) for key in orca.ROUTE_FIELDS)
            or any(len({entry[key] for entry in [*history, address]}) != len(history) + 1
                   for key in ("task_id", "dispatch_id"))):
        raise ValueError("Invalid Orca Worker recovery history")
    effective = dict(original, **{key: address[key] for key in orca.ROUTE_FIELDS + orca.RECOVERY_FIELDS})
    if not same_executor(effective, address):
        raise ValueError("Recovered Orca Worker does not match the original claim")
    return effective


def guard_dispatch(repo: str, number: int) -> dict | None:
    """Return the checked dispatch, including the current route after recovery."""
    row = dispatch_record(repo, number)
    if row and row["phase"] != "claimed":
        raise ValueError(f"Orca dispatch {row['phase']} for {repo}#{number}. Verify the existing intent before proceeding")
    if row and not is_orca_executor(row.get("thread_id") or ""):
        raise ValueError("Orca dispatch is missing its claimed executor binding")
    if row and "dispatch_id" in row:
        binding = orca._executor_record(orca.executor_path(row["thread_id"]))
        if not binding or not same_executor(row, binding):
            raise ValueError("Orca Worker does not match the claimed dispatch")
    return row


def native_ticket_owners(repo: str, number: int, path: str | None, *, replace: bool) -> list[dict]:
    """Check native dispatch and claim independently under the ticket lock."""
    row = guard_dispatch(repo, number)
    if row and "executor" in row:
        if not row.get("dispatch_id"):
            raise ValueError("Unconfirmed Orca Worker dispatch. Check the existing intent")
        if not replace:
            raise ValueError("Use --replace to take over from a released Orca Worker")
    return live_ticket_owners(repo, number, path)


def resolve_dispatch(args, settings) -> None:
    """Resolve the transport independently of the agent, before any ticket writes."""
    args.executor = args.executor or settings.executor.default
    args.via = args.via or settings.executor.via
    args.bot_sender = None
    if args.via == "auto":
        if orca.in_chat_or_terminal():
            from dkitchen import roles
            try:
                args.bot_sender = roles.bot_sender(settings)
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                raise ValueError(f"Cannot select a route automatically: {exc}. "
                                 "Use --via native or --via orca to select one explicitly.") from exc
            args.via = "orca"
        else:
            args.via = "native"
    if args.via == "orca" and (not (args.issue or args.parent) or not args.cwd or not args.name
                               or args.print or args.replace or args.model is not None
                               or args.project is not None or args.socket is not None):
        raise ValueError("Orca dispatch requires --issue N or --parent N, --cwd PATH and --name NAME, "
                         "without --print, --replace, --model, --project or --socket")


def orca_checkout(cwd: Path) -> dict:
    from dkitchen import copies

    shared_main = copies.shared_main_checkout(cwd)
    try:
        return orca.executor_worktree(cwd, shared_main=shared_main)
    except orca.ExecutorError as exc:
        raise ValueError(f"{exc}. Check that the code repository is registered as a Git project in local Orca") from exc


def check_orca_dispatch(cwd: Path, tree: dict, sender) -> None:
    if orca.protects_copy(cwd, dispatch=tree):
        raise ValueError("An Orca executor already protects this worktree")
    if sender:
        sender.validate()


def main_child_request(repo: str, parent: int, cwd: Path, title: str, message: str) -> str:
    """A shared checkout cannot by itself prevent a retry opening a duplicate child."""
    request = route_pin({"parent": parent, "cwd": str(cwd), "title": title, "message": message})
    for path in dispatch_path(repo, parent).parent.glob("*.json"):
        row = json.loads(path.read_bytes(), object_pairs_hook=orca._unique_fields)
        if isinstance(row, dict) and row.get("child_request") == request and row.get("phase") != "claimed":
            raise ValueError(f"Check the existing child {repo}#{path.stem} before repeating --parent")
    return request


def open_dispatch_child(args, settings, override, parser) -> int:
    args.message, args.message_file = message_text(args.message, args.message_file, None), None
    if not args.message.strip():
        raise ValueError("The first message (--message or --message-file) must not be empty.")
    title = (args.title or args.name or "").strip()
    if not title:
        parser.error("--parent needs --title or --name for the sub-ticket's title")
    if args.via == "orca":
        cwd = Path(args.cwd)
        args.parent_tree = orca_checkout(cwd)
        check_orca_dispatch(cwd, args.parent_tree, args.bot_sender)
        if args.parent_tree.get("shared_main"):
            args.child_request = main_child_request(args.repo, args.parent, cwd, title, args.message)
    body = settings.sessions.parent.format(parent=args.parent)
    return create_sub_issue(args.repo, args.parent, title, body + (f"\n\n{override}" if override else ""))


def dispatch_ticket(args, settings, where: Path | None, parser) -> int:
    args.repo = args.bot_sender.repo if args.bot_sender else settings.repository()
    override = dependency_note(settings, args.repo, args.parent or args.issue, args.deps_open)
    if args.parent is not None or not override:
        args.deps_open = None
    if args.show_recent:
        print_recent_open_issues(args.repo, exclude=args.parent or args.issue)
    with ExitStack() as stack:
        if args.via == "orca":
            from dkitchen import copies

            if where is None:
                raise ValueError("--cwd must name an existing directory")
            args.cwd = str(where)
            # A new child has no ticket to lock yet. Existing tickets on
            # main can start independently while their Workers become ready.
            if args.parent is not None or not copies.shared_main_checkout(where):
                lock = run_registry().parent / "orca" / "worktrees" / f"{route_pin(args.cwd)}.lock"
                stack.enter_context(writer(lock, blocking=True))
        if args.parent is not None:
            args.issue = open_dispatch_child(args, settings, override, parser)
        if args.name is not None:
            args.name = settings.sessions.session_name(issue=args.issue, name=args.name, repo=args.repo)
        with dispatch_lock(args.repo, args.issue):
            return new_task(args)


def dispatch_orca(args, cwd: Path, message: str) -> int:
    from dkitchen import orca_worker

    repo, number = args.repo, args.issue
    path = dispatch_path(repo, number)
    prior = dispatch_record(repo, number)
    if prior:
        raise ValueError(f"Orca dispatch already recorded ({prior['phase']}). Check {path} before proceeding")
    if ticket_state(f"{repo}#{number}") != "open":
        raise ValueError("Orca dispatch needs an open ticket")
    status = inspect_ticket_owners(repo, number, args.socket)
    if (status.working or status.idle_codex or status.orca_owners or status.codex_unreachable
            or status.missing_codex or status.probe_errors):
        raise ValueError("Orca dispatch requires a ticket with no live or unverified executor")
    pointer = getattr(args, "pointer", "")
    brief = (f"{pointer}\n\n" if pointer else "") + f"Assignment: {args.name}\n\n{message}"
    tree = orca_checkout(cwd)
    if tree.get("shared_main"):
        brief = ("This main checkout is shared. Leave source files and the branch unchanged. "
                 "Use ticket-specific output and scratch paths. If code changes are needed, "
                 "ask for a dedicated linked worktree.\n\n" + brief)
    if args.parent is not None and tree != args.parent_tree:
        raise ValueError(f"Orca worktree changed while opening #{number}. Check the child before dispatching")
    row = dict(tree, repo=repo, ticket=number, owners=status.owners,
               executor=args.executor, name=args.name, cwd=str(cwd), thread_id=str(uuid4()), phase="launching",
               brief=brief, brief_sha256=route_pin({"brief": brief}), deps_open=args.deps_open)
    if args.parent is not None and tree.get("shared_main"):
        row["child_request"] = args.child_request
    # The ticket lock is already held. Reserve the checkout across different tickets too.
    with writer(path.parents[2] / "reserve.lock", blocking=True):
        check_orca_dispatch(cwd, tree, args.bot_sender)
        save_dispatch(path, row)

    # worker-start submits its spec immediately. Release the assignment only in the verified claim.
    # Orca defaults to worker_done for pending CI or review unless the task explicitly asks to wait.
    spec = (f"From the worktree root, first run `ding claim {repo}#{number} --orca-worker {row['thread_id']}`. "
            "This command prints your assignment. Stop if it fails.\n\n"
            "This task requires you to keep waiting for any review, approval, decision, CI check or "
            "long-running job needed to finish the assignment. Follow the ticket's status rules, "
            "end only this turn and keep the Dispatch open. Do not send `worker_done` while waiting. "
            "Resume when notified instead of polling.\n\n"
            "Send `worker_done` exactly once. Use `--outcome succeeded` only when the whole assignment is complete "
            "and `--outcome failed` only when the assignment has ended in a definitive failure.")
    try:
        row.update(orca_worker.start(row, spec))
        orca._check_worktree(row)
    except (OSError, ValueError, RecursionError, subprocess.SubprocessError) as exc:
        if isinstance(exc, orca_worker.LaunchError):
            row.update(exc.pins)
        save_dispatch(path, dict(row, phase="unconfirmed"))
        raise ValueError(f"Orca Worker launch unconfirmed. Do not redispatch. Check {path}. {exc}") from exc
    save_dispatch(path, dict(row, phase="sent"))
    print(f"ding: Orca {args.executor} Worker accepted, awaiting claim. Run {row['run_id']}, "
          f"task {row['task_id']}. Record: {path}", file=sys.stderr)
    print(f"dispatch:{row['dispatch_id']}")
    return 0


def new_task(args) -> int:
    thread_id = None
    stage = "validation"
    try:
        from dkitchen import agy
        executor = args.executor
        explicit_print = getattr(args, "print", False)
        agy_desktop = args.via == "native" and executor == "agy" and not explicit_print and agy.available()
        agy_fallback = getattr(args, "agy_fallback", "tmux")
        agy_tmux = executor == "agy" and not explicit_print and not agy_desktop and agy_fallback == "tmux"
        printing = explicit_print or executor == "claude" or (executor == "agy" and not agy_desktop and not agy_tmux)
        cwd = Path(args.cwd).expanduser().resolve() if args.cwd else None
        if (cwd is None and (executor == "codex" and not printing or agy_tmux)) or (cwd is not None and not cwd.is_dir()):
            raise ValueError("--cwd must name an existing directory.")
        if executor == "codex" and not printing and not (args.name or "").strip():
            raise ValueError("--name is required to create a Codex session.")
        message = message_text(args.message, args.message_file, None)
        if not message.strip():
            raise ValueError("The first message (--message or --message-file) must not be empty.")
        if args.via == "orca":
            stage = "Orca dispatch"
            return dispatch_orca(args, cwd, message)
        if args.issue is not None:
            stage = "owner check"
            owners = native_ticket_owners(args.repo, args.issue, args.socket, replace=getattr(args, "replace", False))
            if owners and not getattr(args, "replace", False):
                named = ", ".join(f"{owner['id']} ({owner.get('name') or 'unnamed'})" for owner in owners)
                raise ValueError(f"#{args.issue} already has an executor that is still working: {named}. "
                                 f"Open a sub-ticket for the new run with --parent {args.issue}, "
                                 "or pass --replace to hand the ticket to a new session")
        if args.issue is not None:
            note = ownership_note(args.repo, args.issue, replace=getattr(args, "replace", False),
                                  deps_open=getattr(args, "deps_open", None))
            if (printing or executor == "agy") and cwd is not None:
                note += f"Work in {cwd}.\n\n"
            message = note + message
        elif executor == "agy" and cwd is not None:
            message = f"Work in {cwd}.\n\n{message}"
        pointer = getattr(args, "pointer", None)
        if printing:
            if pointer:
                message = f"{pointer}\n\n{message}"
            if executor == "claude":
                print("ding: the executor is a Claude Code session, which ding cannot open: open a session with "
                      "the message below, or hand it to the user to open; nothing was created", file=sys.stderr)
                if pointer:
                    print("ding: give that session the kitchen's checkout as an additional directory (`claude "
                          "--add-dir <kitchen>`, or add the folder to the session), so it can read the house rules",
                          file=sys.stderr)
            elif executor == "agy" and not explicit_print:
                print('ding: Antigravity ConversationService is unavailable here and [executor] agy_fallback = "print"; '
                      "open an Antigravity session with the message below, or hand it to the user to open; "
                      "nothing was created", file=sys.stderr)
            sys.stdout.write(message if message.endswith("\n") else message + "\n")
            return 0
        if executor == "agy":
            if pointer:
                message = f"{pointer}\n\n{message}"
            agy_model = getattr(args, "agy_model", "") or ""
            if agy_desktop:
                stage = "ConversationService/CreateConversation"
                tags = ["dkitchen", *([f"issue:{args.issue}"] if args.issue is not None else [])]
                conv = agy.create_conversation(
                    prompt=message,
                    title=args.name,
                    model=agy_model or None,
                    project_id=getattr(args, "agy_project", "") or None,
                    tags=tags,
                )
                cid = conv["id"]
                thread_id = inbox.target(cid, "agy")
                inbox.note_claim(
                    cid,
                    kind="agy",
                    ticket=f"{args.repo}#{args.issue}" if args.issue is not None else None,
                    cwd=str(cwd) if cwd is not None else None,
                    title=args.name,
                )
                print(thread_id)
                return 0
            stage = "tmux launch"
            kitchen_root = getattr(args, "kitchen_root", None)
            add_dirs = (kitchen_root,) if kitchen_root is not None and kitchen_root != cwd else ()
            session_name = agy.launch_tmux(
                cwd=cwd,
                message=message,
                issue=args.issue,
                name=args.name,
                model=agy_model or None,
                project=getattr(args, "agy_project", "") or None,
                add_dirs=add_dirs,
            )
            # stdout stays empty: it carries a `ding send` address, and this session has none until it claims.
            print(f"ding: started an agy executor in tmux session {session_name} (`tmux attach -t {session_name}`). "
                  f"It has no ding address yet: once it runs `ding claim`, #{args.issue}'s `Agy owner:` line names it, "
                  f"so send to '#{args.issue}'", file=sys.stderr)
            return 0
        stage = "connection"
        with app_server(socket_path(args.socket)) as call:
            stage = "thread/start"
            params = {"cwd": str(cwd), "ephemeral": False}
            if pointer:
                params["developerInstructions"] = pointer
            thread = call(stage, params).get("thread")
            try:
                thread_id = str(UUID(thread["id"]))
            except (KeyError, ValueError, TypeError, AttributeError) as exc:
                raise ValueError("Malformed App Server thread ID.") from exc
            stage = "thread/name/set"
            call(stage, {"threadId": thread_id, "name": args.name})
            stage = "turn/start"
            turn = call(stage, {"threadId": thread_id,
                                "input": [{"type": "text", "text": message}]}).get("turn")
            if (not isinstance(turn, dict) or not isinstance(turn.get("id"), str)
                    or not turn["id"] or turn.get("status") not in ("inProgress", "completed")):
                raise ValueError("App Server did not return an accepted turn.")
        print(thread_id)
        return 0
    except (OSError, ValueError, RuntimeError, KeyboardInterrupt) as exc:
        recovery = ""
        if thread_id is not None:
            recovery = f"; session {thread_id}; inspect Desktop or ding board before retrying"
        elif stage == "thread/start":
            recovery = "; session creation is unconfirmed; inspect Desktop or ding board before retrying"
        print(f"ding: new {stage}: {str(exc) or type(exc).__name__}{recovery}", file=sys.stderr)
        return 130 if isinstance(exc, KeyboardInterrupt) else 1


def sent_events(record: Path, thread_id: str, *fields: str) -> Iterator[dict]:
    try:
        with record.open(encoding="utf-8") as lines:
            for line in lines:
                if thread_id not in line or not all(field in line for field in fields):
                    continue
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if isinstance(event, dict) and event.get("thread_id") == thread_id:
                    yield event
    except FileNotFoundError:
        return


def queued_sends(record: Path, thread_id: str, sender: str, route: dict | None = None,
                 *, before: int | None = None) -> dict[str, str]:
    destination = route or {"role": None}
    found = {}
    for event in sent_events(record, thread_id, '"send_result"', '"queued_submission_id"'):
        if (event.get("event") == "send_result" and event.get("sender") == sender
                and (before is None or event.get("timestamp_ns", 0) < before)
                and isinstance(event.get("queued_submission_id"), str)
                and all(event.get(k) == v for k, v in destination.items())):
            found[event["queued_submission_id"]] = event.get("client_message_id")
    return found


def unconfirmed_sends(assignment) -> set[str]:
    pending = set()
    record = run_registry().with_name("sent.jsonl")
    for event in sent_events(record, assignment.thread_id, '"generation"'):
        if not assignment.route.items() <= event.items():
            continue
        if event.get("event") == "superseded":
            for item in event["removed"]:
                if item["deleted"]:
                    pending.discard(item.get("client_message_id"))
        elif event.get("outcome") in {"pending", "unknown", "queued", "queued_behind_active", "accepted"}:
            pending.add(event["client_message_id"])
        else:
            pending.discard(event["client_message_id"])
    return pending


def queue_items(call, thread_id: str) -> list[dict]:
    cursor, seen, queued = None, set(), []
    while True:
        page = call("thread/queue/list", {"threadId": thread_id, **({"cursor": cursor} if cursor else {})})
        if not isinstance(page.get("data"), list):
            raise ValueError("Malformed App Server queue page.")
        queued += page["data"]
        cursor = page.get("nextCursor")
        if cursor is None:
            break
        if not isinstance(cursor, str) or not cursor or cursor in seen:
            raise ValueError("Malformed App Server pagination cursor.")
        seen.add(cursor)
    for submission in queued:
        if not isinstance(submission, dict) or not isinstance(submission.get("id"), str):
            raise ValueError("Malformed App Server queued submission.")
    return queued


def message_queued(call, thread_id: str, client_id: str, message: str) -> bool:
    for item in queue_items(call, thread_id):
        if item.get("clientUserMessageId") == client_id:
            if not same_message(item.get("input"), message):
                raise ValueError("App Server returned different queued message content.")
            return True
    return False


def executor_route(thread_id: str, target: str | None = None) -> dict:
    row = orca.executor_address(thread_id.removeprefix(orca.CHAT_PREFIX))
    issue = re.fullmatch(rf"({ISSUE_REPOSITORY})#([1-9][0-9]*)", target or "")
    if issue and (issue[1].lower(), int(issue[2])) != (row["repo"].lower(), row["ticket"]):
        raise ValueError("Orca executor binding belongs to a different ticket")
    intent = dispatch_record(row["repo"], row["ticket"])
    if "dispatch_id" in row and not intent:
        raise ValueError("Missing Orca Worker dispatch record")
    if intent and (intent["phase"] != "claimed" or not same_executor(intent, row)):
        raise ValueError("Orca executor no longer matches the claimed dispatch")
    if "dispatch_id" in row:
        from dkitchen import orca_worker
        orca_worker.verify(row)
    return row


def executor_delivery(binding: dict, message: str, persist, client_id: str, *, wake: bool = False) -> dict:
    """Persist the request before waiting. A failed wait never authorizes a second send."""
    from dkitchen import orca_mail
    worker = "dispatch_id" in binding
    try:
        if worker:
            send = orca_mail.send_wake if wake else orca_mail.send
            accepted = send(binding, message, client_id)
        else:
            accepted = orca.send_executor(binding, message)
    except orca_mail.WakeUnverified as exc:
        return exc.notification()
    except orca.HandoffRefused as exc:
        return {"outcome": "failed", "wait_state": "refused", "refusal_code": exc.code, "error": str(exc)}
    except orca.HandoffNotSent as exc:
        if wake:
            return {"outcome": "failed", "wait_state": "not_sent", "error": str(exc)}
        return {"outcome": "unknown", "wait_state": "unknown", "error": str(exc)}
    except orca.ExecutorError as exc:
        return {"outcome": "unknown", "request_id": exc.request_id, "message_id": exc.message_id,
                "wait_state": "unknown", "error": str(exc)}
    delivery = {**accepted, "outcome": "accepted", "wait_state": "unknown"}
    persist(delivery)
    try:
        result = (orca_mail.wait(binding, client_id, message=message, message_id=accepted["message_id"])
                  if worker else orca.wait_executor(binding, accepted["request_id"]))
    except (OSError, ValueError) as exc:
        return {**delivery, "error": str(exc)}
    delivery.update(wait_state=result["state"], wait_outcome=result.get("outcome"))
    if result["state"] not in {"timed_out", "done"} or (
            result["state"] == "done" and result.get("outcome") != "success"):
        delivery.update(outcome="unknown", error="Orca did not confirm a successful turn")
    return delivery


def confirm_dispatch(binding: dict, receipt: dict) -> None:
    repo, number = binding["repo"], binding["ticket"]
    with dispatch_lock(repo, number):
        row = dispatch_record(repo, number)
        if not row or row["phase"] not in {"sending", "unconfirmed"}:
            return
        if (any(row.get(key) != value for key, value in binding.items() if key != "phase")
                or row.get("request_id") != receipt["request_id"]
                or row.get("client_message_id") != receipt["client_message_id"]):
            raise ValueError("Orca dispatch changed while checking the first message")
        save_dispatch(dispatch_path(repo, number), dict(row, phase="sent", outcome="accepted",
                                                        wait_state="done", wait_outcome="success", error=None))


def _worker_route_at(current: dict, dispatch_id: str) -> dict | None:
    """Reconstruct the exact binding prefix at a Dispatch in the verified recovery chain."""
    if not dispatch_id or not current.get("dispatch_id"):
        return None
    if current["dispatch_id"] == dispatch_id:
        return current
    history = current.get("previous_dispatches", [])
    for index, route in enumerate(history):
        if route["dispatch_id"] != dispatch_id:
            continue
        previous = dict(current, **route)
        previous.pop("worktree_missing", None)
        if index:
            previous["previous_dispatches"] = history[:index]
        else:
            for key in orca.RECOVERY_FIELDS:
                del previous[key]
        return previous
    return None


def worker_receipt_address(binding: dict) -> dict:
    thread = binding.get("thread_id")
    current = orca._executor_record(orca.executor_path(thread)) if thread else None
    if not current or current.get("mode") != "structured":
        return binding
    try:
        verified, status = orca.verified_claim(thread)
    except orca.ExecutorError:
        # The original runtime can still confirm delivery when the completion report is missing.
        if current == binding:
            return binding
        raise
    if current != verified:
        raise ValueError("Orca Worker changed during delivery lookup")
    runtime = status.receipt_runtime or current["runtime_id"]
    if _worker_route_at(current, binding.get("dispatch_id")) == binding:
        return dict(binding, runtime_id=runtime)
    raise ValueError("Orca receipt does not match a verified previous Dispatch")


def executor_result(receipt: dict, record: Path) -> dict:
    request = receipt.get("request_id")
    binding = receipt.get("orca_binding")
    worker = binding and "dispatch_id" in binding
    if worker:
        if receipt.get("event") == "notification" and (
                receipt.get("wait_state") in ("refused", "not_sent") or receipt.get("error") in _LEGACY_UNSENT):
            run = {"record": str(record), "thread_id": receipt["thread_id"], "run_id": receipt["run_id"]}
            missed = _run_result(run, strict=True).missed
            return {"state": missed.reason if missed else "unknown"}
        if receipt.get("wait_state") == "refused":
            return {"state": "refused"}
        request = receipt["client_message_id"]
    if not request or not binding:
        return {"state": "unknown"}
    if receipt.get("wait_state") == "done" and receipt.get("wait_outcome") == "success":
        return {"request_id": request, "message_id": receipt.get("message_id"), "state": "done", "outcome": "success"}
    if worker:
        from dkitchen import orca_mail
        result = orca_mail.wait(worker_receipt_address(binding), request, message=receipt.get("message"),
                                message_id=receipt.get("message_id"))
        if result.get("message_id"):
            receipt["message_id"] = result["message_id"]
        receipt["request_id"] = request
    else:
        result = orca.wait_executor(binding, request)
    if result["state"] == "done" and result.get("outcome") == "success":
        if binding.get("operation_id") and not binding.get("thread_id"):
            confirm_dispatch(binding, receipt)
        kind = "notification" if receipt.get("run_id") else "send_result"
        with writer(record), ExitStack() as stack:
            saved = worker_job_record(receipt["run_id"]) if worker and kind == "notification" else None
            if saved and saved.exists() and not saved.samefile(record):
                stack.enter_context(writer(saved))
                pinned = _job_events(receipt, saved, strict=True, private=True)
                if (not pinned or pinned[0].get("client_message_id") != request
                        or pinned[0].get("orca_binding") != binding):
                    raise ValueError("Worker notification does not match the saved job")
            else:
                saved = None
            _write_job_event(record, {**receipt, "event": kind, "outcome": "accepted",
                                      "wait_state": "done", "wait_outcome": "success", "error": None,
                                      "timestamp_ns": time.time_ns()}, saved)
    return {**result, "message_id": receipt.get("message_id")}


_PENDING_CODEX_WAKE = ("queued", "queued_behind_active", "accepted", "unknown")


def check_delivery(client_id: str, record: Path, explicit: str | None) -> dict:
    """Look up a delivery without resending or loading the thread."""
    receipt = {}
    with ExitStack() as stack:
        lines = stack.enter_context(record.open(encoding="utf-8")) if record.exists() else ()
        for line in lines:
            if client_id not in line:
                continue
            event = json.loads(line)
            if not isinstance(event, dict):
                continue
            if (event.get("event") == "superseded" and receipt
                    and event.get("thread_id") == receipt.get("thread_id")
                    and any(isinstance(item, dict) and item.get("deleted") is True
                            and item.get("client_message_id") == client_id for item in event.get("removed", []))):
                return {"state": "superseded"}
            if (event.get("client_message_id") == client_id
                    and event.get("event") in {"send_intent", "send_result", "task_exit", "notification", "orca_request"}):
                receipt.update(event)
    incomplete = receipt.get("run_id") and not receipt.get("orca_binding") and "message" not in receipt
    if (not receipt or incomplete) and record != run_registry().with_name("sent.jsonl"):
        # The scratch path printed at launch can be missing, incomplete or reused for another job.
        target = str(record.resolve())
        for run in registered_runs(strict=True):
            native = run.get("native_receipt") and run["client_message_id"] == client_id
            if run["record"] == target and (run.get("worker_receipt") or native):
                saved = worker_job_record(run["run_id"])
                events = _job_events(run, saved, strict=True, private=True)
                if saved != record and events and events[0].get("client_message_id") == client_id:
                    return check_delivery(client_id, saved, explicit)
    if not receipt:
        if record == run_registry().with_name("sent.jsonl"):
            # Watch events have inbox IDs but no sender-side entry in sent.jsonl.
            from dkitchen import config
            repo = config.load().repo
            if repo and (mail := orca.delivery(repo, client_id))["state"] != "unknown":
                return mail
        raise ValueError(f"No message {client_id} in {record}")
    if (receipt.get("role") and "delivery_thread_id" not in receipt
            and receipt["event"] in {"task_exit", "notification"} and receipt.get("outcome", "unknown") == "unknown"):
        # The role may have moved since launch. Only the send log knows which holder was contacted.
        log = run_registry().with_name("sent.jsonl")
        if log.exists() and not record.samefile(log):
            try:
                return check_delivery(client_id, log, explicit)
            except ValueError:
                pass
        return {"state": "unknown"}
    thread_id = receipt.get("delivery_thread_id", receipt.get("thread_id"))
    if "orca_binding" in receipt or (thread_id and thread_id.startswith(orca.CHAT_PREFIX)):
        return executor_result(receipt, record)
    if thread_id and inbox.is_target(thread_id):
        raise ValueError("delivery supports Codex threads and Orca Bot inboxes")
    if receipt.get("outcome") in ("failed", "role_moved"):
        return {"state": receipt["outcome"]}
    if isinstance(thread_id, str) and thread_id.startswith(orca.PREFIX):
        if not receipt.get("repo"):
            return {"state": "unknown"}
        return orca.delivery(receipt["repo"], client_id)
    message = receipt.get("message")
    if not isinstance(thread_id, str) or not thread_id or not isinstance(message, str):
        raise ValueError("Incomplete message receipt")
    job = bool(receipt.get("run_id") and "role" not in receipt and "delivery_thread_id" not in receipt
               and receipt.get("outcome", "unknown") in _PENDING_CODEX_WAKE)
    result = native_delivery_state(thread_id, client_id, message, explicit, verify_queue=job)
    if job and result["state"] == "completed":
        _confirm_native_wake(receipt, record, result["turn_id"])
    return result


def native_delivery_state(thread_id: str, client_id: str | None, message: str | None, explicit: str | None,
                          *, verify_queue: bool = True) -> dict:
    """A turn alone cannot clear a job if the same wake is still queued."""
    path = socket_for_thread(thread_id, explicit)
    with app_server(path) as call:
        if message is None:
            # A lost legacy job has no client ID. Require the whole queue to be empty.
            queued = any(not client_id or item.get("clientUserMessageId") == client_id
                         for item in queue_items(call, thread_id))
            return {"state": "queued" if queued else "unknown"}
        turn = started_message(call, thread_id, client_id, message)
        if (verify_queue or not turn) and message_queued(call, thread_id, client_id, message):
            return {"state": "queued"}
        if turn:
            state = "in_progress" if turn["status"] == "inProgress" else turn["status"]
            return {"state": state, "turn_id": turn["id"]}
    return {"state": "unknown"}


def _confirm_native_wake(receipt: dict, record: Path, turn_id: str) -> None:
    """Append evidence to the registered job only after verifying the original exit under lock."""
    run_id = receipt["run_id"]
    matches = [run for run in registered_runs(strict=True) if run["run_id"] == run_id]
    if not matches:
        return  # A standalone delivery log has no local job to reconcile.
    run = matches[0]
    caller = Path(run["record"])
    saved = worker_job_record(run_id) if run.get("native_receipt") else None
    if (len(matches) != 1 or run.get("worker_receipt") or run["thread_id"] != receipt["thread_id"]
            or run.get("client_message_id", receipt["client_message_id"]) != receipt["client_message_id"]
            or record.resolve() not in (caller, saved)):
        raise ValueError("Delivery does not match the registered native job")
    with writer(run_registry().parent / "run-locks" / f"{run_id}.lock"), ExitStack() as locks:
        events, restored = _job_evidence(run, strict=True)
        if not restored and caller.is_file():
            locks.enter_context(writer(caller))
        if saved and saved.is_file() and saved.stat().st_size:
            locks.enter_context(writer(saved))
        else:
            saved = None
        if (not events or _job_evidence(run, strict=True) != (events, restored)
                or events[0]["event"] != "task_exit" or type(events[0].get("exit_code")) is not int
                or events[0]["exit_code"] != receipt.get("exit_code") or events[0].get("message") != receipt["message"]
                or any(event.get("client_message_id") != receipt["client_message_id"]
                       or "orca_binding" in event or "role" in event or "delivery_thread_id" in event
                       for event in events)):
            raise ValueError("Native job changed during delivery lookup")
        last = events[-1]
        if (last["event"] == "notification" and last.get("outcome") == "started"
                and last.get("turn_id") == turn_id and last.get("turn_status") == "completed"):
            return  # Proof was saved privately, but the caller copy missed the append.
        if len(events) > 2 or (len(events) == 2 and (
                last["event"] != "notification" or last.get("outcome") not in _PENDING_CODEX_WAKE)):
            raise ValueError("Native job has a different delivery receipt")
        proof = {"event": "notification", "run_id": run_id, "thread_id": run["thread_id"],
                 "client_message_id": receipt["client_message_id"], "outcome": "started",
                 "turn_id": turn_id, "turn_status": "completed", "timestamp_ns": time.time_ns(), "error": None}
        if restored:
            # The caller path may now belong to an unrelated job.
            append_jsonl(saved, proof)
        else:
            _write_job_event(caller, proof, saved)


def supersede_queued(thread_id: str, path: str, sent: dict[str, str]) -> list[dict]:
    """Delete the session's still-queued submissions among `sent`; return what was found and deleted."""
    clients = {client: submission for submission, client in sent.items() if client}
    removed = []
    with app_server(path) as call:
        for submission in queue_items(call, thread_id):
            if submission["id"] not in sent and submission.get("clientUserMessageId") not in clients:
                continue
            deleted = call("thread/queue/delete", {"threadId": thread_id, "queuedSubmissionId": submission["id"]})
            removed.append({"queued_submission_id": submission["id"],
                            "client_message_id": submission.get("clientUserMessageId"),
                            "deleted": deleted.get("deleted") is True})
    return removed


def sent_log() -> Path:
    record = run_registry().with_name("sent.jsonl")
    record.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with writer(record, blocking=True):
        record.chmod(0o600)
    return record


def send(args, record: Path, client_id: str, sender: str | None, modes: dict, bound_role=None) -> tuple[dict, dict]:
    role_name = getattr(args, "role", None)
    event = {
        "event": "send_intent", "client_message_id": client_id, "sender": sender,
        "target": f"role:{role_name}" if role_name is not None else (
            args.thread_id if args.issue is None else f"#{args.issue}"),
        "thread_id": None, "message": args.message, "outcome": "failed", "error": None,
    }
    event.update(modes)
    path = assignment = None
    try:
        if role_name is not None:
            from dkitchen import config, roles
            assignment = (roles.current_assignment(bound_role.repo, bound_role.role) if bound_role
                          else roles.assignment(role_name, config.load()))
        elif args.issue is None and args.thread_id and args.thread_id.startswith(orca.PREFIX):
            from dkitchen import config, roles
            assignment = roles.by_address(args.thread_id, config.load())
        else:
            event["target"] = normalize_target(args.thread_id, args.issue)
            event["thread_id"] = resolve_target(event["target"], None, args.socket)
        if assignment:
            event.update(thread_id=assignment.thread_id, **assignment.route)
        if is_orca_executor(event["thread_id"]):
            if modes:
                raise ValueError("Orca executors only accept queued messages. Use ding relay --queue "
                                 "without --interrupt, --steer or --supersede")
            event["orca_binding"] = executor_route(event["thread_id"], event["target"])
        elif assignment and assignment.binding:
            for mode in ("interrupt", "steer", "supersede"):
                if modes.get(mode):
                    raise ValueError(f"--{mode} is unavailable for Orca Bot inboxes")
        elif inbox.is_target(event["thread_id"]):
            if modes.get("interrupt"):
                name = inbox.label(inbox.kind_of(event["thread_id"]))
                raise ValueError(f"--interrupt cannot stop a {name} session's turn; send without it")
        else:
            path = socket_for_thread(event["thread_id"], args.socket)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        event["error"] = str(exc) or type(exc).__name__
    if event["error"] is None:
        event["outcome"] = "pending"
    event["timestamp_ns"] = time.time_ns()
    with writer(record, blocking=True):
        append_jsonl(record, event)
    if event["error"]:
        print(f"ding: {event['error']}", file=sys.stderr)
        return event, {"outcome": "failed", "error": event["error"]}
    try:
        delivery = dispatch_send(record, event, path, assignment, modes, getattr(args, "bot_sender", None))
    except (OSError, ValueError) as exc:
        delivery = {"outcome": "failed", "error": str(exc) or type(exc).__name__}
    event.update(delivery, event="send_result", timestamp_ns=time.time_ns())
    try:
        with writer(record, blocking=True):
            append_jsonl(record, event)
    except OSError as exc:
        print(f"ding: sent log failed ({record}); delivery outcome: {event['outcome']}; "
              f"do not blindly resend: {exc}", file=sys.stderr)
        event["log_error"] = str(exc)
        delivery["log_error"] = str(exc)
    return event, delivery


def send_task(args, *, bound_role=None) -> int:
    record = sent_log()
    modes = {name: True for name in ("steer", "supersede", "interrupt") if getattr(args, name, False)}
    event, _ = send(args, record, str(uuid4()), args.sender, modes, bound_role)
    if event["event"] != "send_result" or "log_error" in event:
        return 1
    if inbox.is_target(event["thread_id"]):
        return report_inbox(args, event, record)
    warning = "; do not blindly resend" if event["outcome"] in {"queued", "unknown"} else ""
    detail = f"; {event['error']}" if event["error"] else ""
    print(f"ding: {event['outcome']}{warning}{detail}; id: {event['client_message_id']}; record: {record}", file=sys.stderr)
    if event["outcome"] == "queued_behind_active" and not modes.get("steer") and not modes.get("interrupt"):
        print("ding: hint: session is active; pass --steer to insert into the current turn", file=sys.stderr)
    return 0 if event["outcome"] in {"started", "steered", "accepted", "queued_behind_active", "inbox_queued"} else (
        130 if event["error"] == "KeyboardInterrupt" else 1)


def dispatch_send(record: Path, event: dict, path: str | None, assignment, modes: dict, bot_sender=None) -> dict:
    target = event["thread_id"]
    route = assignment.route if assignment else None
    local = inbox.is_target(target)
    if local and modes.get("steer"):
        name = inbox.label(inbox.kind_of(target))
        print(f"ding: a {name} session reads its inbox between turns; --steer queues the message there",
              file=sys.stderr)
    with ExitStack() as locks:
        if local and modes.get("supersede"):
            locks.enter_context(inbox.reader_lock(target))
        if assignment:
            locks.enter_context(assignment.locked())
        if bot_sender:
            bot_sender.validate()
        if "orca_binding" in event:
            binding = event["orca_binding"]
            locks.enter_context(dispatch_lock(binding["repo"], binding["ticket"]))
            if executor_route(binding["thread_id"], event["target"]) != binding:
                raise ValueError("Orca executor changed while preparing delivery")

            def persist(delivery):
                with writer(record, blocking=True):
                    append_jsonl(record, {**event, **delivery, "event": "orca_request", "timestamp_ns": time.time_ns()})
            return executor_delivery(binding, event["message"], persist, event["client_message_id"])
        if assignment and assignment.binding:
            return orca.enqueue(event)
        if local:
            return inbox.deliver(target, event["message"], event["sender"], route=route,
                                 message_id=event["client_message_id"], supersede=bool(modes.get("supersede")))
    replace = modes.pop("supersede", False)
    if replace and not assignment:
        remove_queued(record, event, path, route)
    delivery = deliver_message(target, event["message"], path, event["client_message_id"], **modes)
    if replace and assignment and delivery["outcome"] in {"started", "steered", "accepted", "queued_behind_active"}:
        remove_queued(record, event, path, route)
    return delivery


def remove_queued(record: Path, event: dict, path: str, route: dict | None) -> None:
    superseded = {"event": "superseded", "client_message_id": event["client_message_id"],
                  "sender": event["sender"], "thread_id": event["thread_id"], "removed": [], "error": None, **(route or {})}
    try:
        earlier = queued_sends(record, event["thread_id"], event["sender"], route, before=event["timestamp_ns"])
        superseded["removed"] = supersede_queued(event["thread_id"], path, earlier)
    except (OSError, ValueError, RuntimeError) as exc:
        superseded["error"] = str(exc) or type(exc).__name__
        print(f"ding: could not remove earlier queued messages ({superseded['error']})",
              file=sys.stderr)
    superseded["timestamp_ns"] = time.time_ns()
    try:
        with writer(record, blocking=True):
            append_jsonl(record, superseded)
    except OSError as exc:
        print(f"ding: could not log superseded messages: {exc}", file=sys.stderr)
    deleted = [item["queued_submission_id"] for item in superseded["removed"] if item["deleted"]]
    if deleted:
        print(f"ding: removed {len(deleted)} earlier queued message(s) from {event['sender']}: "
              f"{', '.join(deleted)}", file=sys.stderr)


def report_inbox(args, event: dict, record: Path) -> int:
    if event.get("withdrawn"):
        print(f"ding: withdrew {len(event['withdrawn'])} earlier unread message(s) from {args.sender}",
              file=sys.stderr)
    if event["outcome"] == "no_listener" and getattr(args, "allow_no_listener", False):
        print(f"ding: inbox_queued (no live listener; message saved to inbox); "
              f"inbox: {event.get('inbox')}; record: {record}", file=sys.stderr)
        return 0
    detail = f"; {event['error']}" if event.get("error") else ""
    print(f"ding: {event['outcome']}{detail}; inbox: {event.get('inbox')}; record: {record}", file=sys.stderr)
    return {"inbox_queued": 0, "no_listener": NO_LISTENER_EXIT}.get(event["outcome"], 1)


def no_listener_note(target: str) -> str:
    """What a caller of `ding send` says when it exits NO_LISTENER_EXIT."""
    return (f"queued in the inbox of {target}, but no `ding inbox --wait` is running there; the session reads it when "
            "its waiter starts again, and `ding watch` reports the missing waiter. Do not resend")


def task_exit_code(command: list[str], *, env: dict | None = None) -> tuple[int, str | None]:
    try:
        child = subprocess.Popen(command, env=env)
    except OSError as exc:
        return (127 if isinstance(exc, FileNotFoundError) else 126), str(exc)
    try:
        code = child.wait()
    except KeyboardInterrupt:
        child.send_signal(signal.SIGINT)
        try:
            code = child.wait(timeout=5)
        except (subprocess.TimeoutExpired, KeyboardInterrupt):
            child.kill()
            child.wait()
            code = -signal.SIGINT
    return (128 - code if code < 0 else code), None


def wake_socket(thread_id: str, explicit: str | None, hint: str | None) -> str:
    if is_orca_executor(thread_id):
        raise ValueError("Orca executors are read-only")
    # Only retry discovery before submitting anything. A lost acknowledgement is ambiguous.
    if hint and not explicit:
        try:
            with app_server(hint) as call:
                if delivery_status(call, thread_id)["type"] in {"active", "idle"}:
                    return hint
        except AppServerUnauthorized:
            raise
        except (OSError, ValueError):
            pass
    return socket_for_thread(thread_id, explicit)


def run_task(args, command: list[str]) -> int:
    from dkitchen import native_jobs, orca_mail, watch

    binding = getattr(args, "orca_binding", None)
    if binding and "dispatch_id" in binding:
        # A pipx upgrade during the job must not mix new wake code with this wrapper's modules.
        from dkitchen import orca_bridge  # noqa: F401
    if is_orca_executor(args.thread_id) and not binding:
        raise ValueError("Missing verified Orca executor for this job")
    if getattr(args, "orca_pin", None) and (not binding or args.orca_pin != route_pin(binding)):
        raise ValueError("Orca executor changed before job start")
    record = Path(args.record)
    progress = Path(args.progress) if getattr(args, "progress", None) else None
    expect = getattr(args, "expect_hours", None)
    native = not binding and not getattr(args, "bound_role", None) and not getattr(args, "watch_log", None)
    if getattr(args, "native_pin", None) and not native:
        raise ValueError("Native job target changed before launch")
    native_client = str(uuid4()) if native else None
    with writer(record), ExitStack() as running:
        # Handback must see the registered job or complete before this final check.
        with ExitStack() as starting:
            ticket = None
            if native:
                ticket = native_jobs.register_ticket(args.thread_id, getattr(args, "native_ticket", None),
                                                     getattr(args, "native_pin", None), starting)
            if binding:
                starting.enter_context(dispatch_lock(binding["repo"], binding["ticket"]))
                if executor_route(args.thread_id) != binding:
                    raise ValueError("Orca executor changed before job registration")
            worker = bool(binding and "dispatch_id" in binding)
            run_id = running.enter_context(registered_run(args.thread_id, record, progress, expect,
                                                          worker_receipt=worker, native_client=native_client,
                                                          ticket=ticket))
            receipt = worker_job_record(run_id) if worker or native else None
            if receipt:
                running.enter_context(writer(receipt))
        child_env = os.environ.copy()
        child_env["DING_RUN_ID"] = run_id
        watch_log = getattr(args, "watch_log", None)
        if watch_log:
            command = [sys.executable, str(Path(__file__).resolve()), "watch", "--watch-worker", *command]
        code, error = task_exit_code(command, env=child_env)
        if watch_log:
            status = "batch ready" if code == 0 else f"failed (exit {code})"
            args.message = ("ding watch stopped after role handoff" if code == watch.ROLE_MOVED else
                            f"ding watch {status}. Read {watch_log} and handle the batch or failure before rearming.")
        client_id = native_client or str(uuid4())
        _write_job_event(record, {
            "event": "task_exit", "run_id": run_id, "thread_id": args.thread_id,
            **({"orca_binding": binding} if binding else {}),
            **(args.bound_role.route if getattr(args, "bound_role", None) else {}),
            "client_message_id": client_id, "message": args.message,
            "exit_code": code, "error": error, "timestamp_ns": time.time_ns(),
        }, receipt)
        notification = {
            "event": "notification", "run_id": run_id, "thread_id": args.thread_id,
            "client_message_id": client_id, "outcome": "failed", "error": None,
        }
        try:
            if watch_log and code == watch.ROLE_MOVED:
                notification["outcome"] = "role_moved"
            elif getattr(args, "bound_role", None):
                log = run_registry().with_name("sent.jsonl")
                if log.exists() and record.samefile(log):
                    raise ValueError("choose a run record separate from the sent log")
                log = sent_log()
                notification["outcome"] = "unknown"
                event, delivery = send(args, log, client_id, "ding run", {}, args.bound_role)
                notification.update(delivery, delivery_thread_id=event["thread_id"])
                if "repo" in event:
                    notification.update(repo=event["repo"], role=event["role"], generation=event["generation"])
            elif binding:
                notification["orca_binding"] = binding
                if "dispatch_id" in binding:
                    notification["wait_state"] = "not_sent"
                    orca_mail.probe_wake(binding)
                elif executor_route(args.thread_id) != binding:
                    raise ValueError("Orca executor changed during job")
                notification.update(outcome="unknown", wait_state="unknown")

                def persist(delivery):
                    _write_job_event(record, {**notification, **delivery, "event": "orca_request",
                                              "timestamp_ns": time.time_ns()}, receipt)
                notification.update(executor_delivery(binding, args.message, persist, client_id, wake=True))
            elif inbox.is_target(args.thread_id):
                notification.update(inbox.deliver(args.thread_id, args.message, "ding run", message_id=client_id))
            else:
                path = wake_socket(args.thread_id, args.socket, getattr(args, "launch_socket", None))
                notification.update(deliver_message(args.thread_id, args.message, path, client_id))
        except orca_mail.WakeUnverified as exc:
            notification.update(exc.notification())
        except (OSError, ValueError, KeyboardInterrupt) as exc:
            notification["error"] = str(exc) or type(exc).__name__
        except Exception as exc:  # noqa: BLE001 - the wrapper must preserve the job's exit and wake receipt
            # Keep the last provable state. A submission might already have reached the Worker.
            notification["error"] = orca_mail.report_wake_error(exc)
        notification["timestamp_ns"] = time.time_ns()
        try:
            _write_job_event(record, notification, receipt)
        except OSError as exc:
            print(f"ding: notification record failed ({record}): {exc}", file=sys.stderr)
            return code
        finally:
            if alert := notification.keys() & orca.WAKE_ALERTS:
                try:
                    watch.record_wake_alert(binding["repo"], binding["ticket"], run_id, code, reason=alert.pop())
                except OSError as exc:
                    print(f"ding: could not record Worker wake alert for {run_id}: {exc}", file=sys.stderr)
                except Exception as exc:  # noqa: BLE001 - alert failures must not replace the job exit
                    orca_mail.report_wake_error(exc)
        warning = "; do not blindly resend" if notification["outcome"] in {"queued", "unknown"} else ""
        detail = f"; {notification['error']}" if notification["error"] else ""
        print(f"ding: {notification['outcome']}{warning}{detail}; id: {client_id}; record: {record}", file=sys.stderr)
        return code


def launch_preflight(args, command: list[str], record: Path, launch_id: str, settings) -> bool:
    if not settings.preflight and args.skip_preflight is None:
        return True
    receipt = record.parent / f"{launch_id}.preflight.json"
    event = {
        "event": "preflight", "launch_id": launch_id, "name": args.name,
        "argv": list(settings.preflight), "exit_code": None, "duration_seconds": 0,
        "receipt_path": str(receipt), "receipt_sha256": None,
        "skip_reason": args.skip_preflight, "timed_out": False, "error": None,
    }
    with writer(record):
        if args.skip_preflight is None:
            environment = dict(os.environ, DING_LAUNCH_NAME=args.name,
                               DING_LAUNCH_COMMAND=json.dumps(command), DING_LAUNCH_CWD=str(Path.cwd()),
                               DING_PREFLIGHT_RECEIPT=str(receipt))
            started = time.monotonic()
            try:
                result = subprocess.run(settings.preflight, cwd=Path.cwd(), env=environment,
                                        timeout=settings.preflight_timeout)
                event["exit_code"] = result.returncode
            except subprocess.TimeoutExpired:
                event.update(exit_code=124, timed_out=True)
            except OSError as exc:
                event.update(exit_code=127 if isinstance(exc, FileNotFoundError) else 126, error=str(exc))
            event["duration_seconds"] = time.monotonic() - started
            try:
                import hashlib

                with receipt.open("rb") as handle:
                    digest = hashlib.sha256()
                    for block in iter(lambda: handle.read(65536), b""):
                        digest.update(block)
                event["receipt_sha256"] = digest.hexdigest()
            except FileNotFoundError:
                pass
        event["timestamp_ns"] = time.time_ns()
        append_jsonl(record, event)
    if event["exit_code"] not in {None, 0}:
        detail = "; timeout" if event["timed_out"] else ""
        if event["error"]:
            detail += f"; {event['error']}"
        print(f"ding: preflight refused (exit {event['exit_code']}); receipt: {receipt}{detail}", file=sys.stderr)
        return False
    if event["receipt_sha256"]:
        print(f"ding: preflight receipt: {receipt}; sha256: {event['receipt_sha256']}")
    return True


def launch_requirements(args, settings) -> None:
    """Refuse a launch that lacks a flag `[launch] require` lists; --no-progress REASON exempts --progress."""
    missing = []
    if "progress" in settings.require and not args.progress and args.no_progress is None:
        missing.append("--progress PATH (or --no-progress REASON for a task with no progress file)")
    if "expect_hours" in settings.require and args.expect_hours is None:
        missing.append("--expect-hours H")
    if missing:
        raise ValueError("[launch] require in .dkitchen.toml needs " + " and ".join(missing) + "; nothing was started")


def record_no_progress(args, record: Path, launch_id: str) -> None:
    if args.no_progress is None:
        return
    with writer(record):
        append_jsonl(record, {"event": "no_progress", "launch_id": launch_id, "name": args.name,
                              "reason": args.no_progress, "timestamp_ns": time.time_ns()})


LAUNCH_LOG = re.compile(r"(?P<name>[A-Za-z0-9][A-Za-z0-9_-]{0,63})-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\.log")


def prune_launch_logs(directory: Path, keep_days: float, tmux: str) -> None:
    """Delete launch logs untouched for keep_days, except those of a ding-NAME session still open."""
    if not keep_days:
        return
    cutoff = time.time() - keep_days * 86400
    old = []
    for path in directory.glob("*.log"):
        match = LAUNCH_LOG.fullmatch(path.name)
        try:
            if match is not None and path.stat().st_mtime < cutoff:
                old.append((path, match["name"]))
        except OSError:
            continue
    if not old:
        return
    try:
        result = subprocess.run([tmux, "list-sessions", "-F", "#{session_name}"],
                                capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"ding: launch logs not pruned: {exc}", file=sys.stderr)
        return
    if result.returncode and not re.search(r"no server running|error connecting", result.stderr or ""):
        print(f"ding: launch logs not pruned: {(result.stderr or '').strip() or result.returncode}", file=sys.stderr)
        return
    open_names = {line.removeprefix("ding-") for line in (result.stdout or "").splitlines() if line.startswith("ding-")}
    for path, name in old:
        if name in open_names:
            continue
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            print(f"ding: launch log not pruned ({path}): {exc}", file=sys.stderr)


def codex_launch_socket(thread_id: str, explicit: str | None) -> str | None:
    """Identify the caller without resuming it. Older servers may omit the source."""
    try:
        origin = socket_for_thread(thread_id, explicit)
        with app_server(origin) as call:
            thread = delivery_thread(call, thread_id)
    except (OSError, ValueError) as exc:
        print(f"ding: cannot verify Codex launch caller: {exc}", file=sys.stderr)
        return None

    match thread.get("source"):
        case {"subAgent": {"thread_spawn": {"parent_thread_id": str(parent)}}} if parent.strip():
            raise ValueError("Codex subagents cannot receive ding launch exit notifications. "
                             "Return the command and run requirements to the parent session to launch it. "
                             "Nothing was started.")
    if isinstance(thread.get("status"), dict) and thread["status"].get("type") in ("active", "idle"):
        return origin
    return None


def background_watch(args, settings, options: list[str]) -> int:
    from dkitchen import watch
    caller = inbox.current_session()
    if not caller or caller[0] != "codex":
        raise ValueError("watch --background requires a Codex session; use plain ding watch on Claude Code or agy")
    repo = settings.repository()
    role, path = watch.target(args, settings, repo)
    moved = watch.holder_check(settings, repo, role)
    tmux = shutil.which("tmux")
    if tmux is None:
        raise ValueError("tmux executable not found in the caller's PATH")
    import hashlib

    lock = path.with_suffix(".lock").resolve()
    name = "watch-" + hashlib.sha256(os.fsencode(lock)).hexdigest()[:24]
    key = [caller[1], repo, role]
    # Serialize discovery and creation across concurrent callers. The watch itself still owns the state lock.
    with writer(lock.with_suffix(".start"), blocking=True):
        deadline = time.monotonic() + 8
        while True:
            if reason := moved():
                raise ValueError(reason)
            result = subprocess.run([tmux, "show-environment", "-t", f"=ding-{name}", "DING_WATCH"],
                                    text=True, capture_output=True, timeout=5)
            if result.returncode:
                break
            owner, record = json.loads(result.stdout.removeprefix("DING_WATCH="))
            # A completed poll may still be delivering its wake. It cannot cover the next round.
            if owner == key and Path(record).is_file() and not Path(record).stat().st_size:
                print(f"ding: already watching in ding-{name}; record: {record}")
                return 0
            if time.monotonic() >= deadline:
                raise ValueError(f"ding-{name} still belongs to another watch or is exiting; retry after it stops")
            time.sleep(0.1)
        # A foreground watch or another tmux server can own this lock.
        with writer(lock):
            pass
        args.name = name
        return launch_task(args, options, watch_key=key)


def calling_executor() -> dict | None:
    if worker := orca.current_worker():
        thread = worker["thread_id"]
    elif not (orca.in_orca() and (thread := os.environ.get("CODEX_THREAD_ID")) and is_orca_executor(thread)):
        return None
    binding = executor_route(thread)
    orca.verify_executor(binding, caller=True)
    return binding


def launch_task(args, command: list[str], *, watch_key: list[str | None] | None = None) -> int:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", args.name):
        raise ValueError("launch name must be 1-64 letters, digits, underscores or hyphens, starting with a letter or digit")
    binding = calling_executor()
    caller = ("orca", binding["thread_id"]) if binding else inbox.current_session()
    if caller is None:
        raise ValueError("launch must run inside a Codex session (CODEX_THREAD_ID), a Claude Code session "
                         "(CLAUDE_CODE_SESSION_ID), or an Antigravity session (ANTIGRAVITY_CONVERSATION_ID), "
                         "which it wakes when the task exits")
    kind, caller_id = caller
    if kind == "codex" and not binding and is_orca_executor(caller_id):
        raise ValueError("Orca executors cannot launch jobs")
    thread_id = caller_id if kind in ("codex", "orca") else inbox.target(caller_id, kind)
    tmux = shutil.which("tmux")
    if tmux is None:
        raise ValueError("tmux executable not found in the caller's PATH")
    from dkitchen import config
    settings = config.load().launch
    if not watch_key:
        launch_requirements(args, settings)
    origin = codex_launch_socket(thread_id, args.socket) if kind == "codex" and not binding else None
    launch_id = str(uuid4())
    launch_records = (run_registry().parent / "launch-records").resolve()
    record = (Path(args.record) if args.record else launch_records / f"{launch_id}.jsonl").resolve()
    log = launch_records / f"{args.name}-{launch_id}.log"
    message = message_text(args.message if args.message is not None else
                           f"Task {args.name} exited; log: {log}; record: {record}", args.message_file, args.sender)
    inner = [os.path.abspath(sys.executable), str(Path(__file__).resolve()), "run", thread_id,
             "--record", str(record)]
    if binding:
        inner.extend(["--orca-pin", route_pin(binding)])
    elif not watch_key:
        from dkitchen import native_jobs
        inner.extend(["--native-pin", native_jobs.launch_pin(thread_id)])
    if getattr(args, "progress", None):
        inner += ["--progress", str(Path(args.progress).resolve())]
    if getattr(args, "expect_hours", None) is not None:
        inner += ["--expect-hours", str(args.expect_hours)]
    launch_records.mkdir(parents=True, exist_ok=True, mode=0o700)
    launch_records.chmod(0o700)
    prune_launch_logs(launch_records, settings.keep_days, tmux)
    if watch_key:
        record.touch(mode=0o600, exist_ok=False)
        inner.extend(["--watch-log", str(log)])
    else:
        record_no_progress(args, record, launch_id)
        if not launch_preflight(args, command, record, launch_id, settings):
            return 1
    message_path = launch_records / f"{launch_id}.message.txt"
    with os.fdopen(os.open(message_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600),
                   "w", encoding="utf-8", newline="") as handle:
        handle.write(message)
        handle.flush()
        os.fsync(handle.fileno())
    os.close(os.open(log, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    _fsync_directory(launch_records)
    inner.extend(["--message-file", str(message_path)])
    if args.socket is not None:
        inner.extend(["--socket", str(Path(args.socket).resolve())])
    elif origin:
        inner.extend(["--launch-socket", origin])
    inner.extend(["--", *command])
    environment = {
        **({"CODEX_THREAD_ID": thread_id} if kind == "codex" else {}), "PATH": os.environ.get("PATH", os.defpath),
        "HOME": os.environ.get("HOME") or str(Path.home()),
        "XDG_STATE_HOME": str(run_registry().parent.parent.resolve()),
        "PYTHONPATH": os.environ.get("PYTHONPATH", ""),
    }
    if kind == "codex" and "CODEX_HOME" in os.environ:
        environment["CODEX_HOME"] = os.environ["CODEX_HOME"]
    if watch_key:
        environment["DING_WATCH"] = json.dumps([watch_key, str(record)])
    arguments = [str(Path(tmux).absolute()), "new-session", "-d", "-s", f"ding-{args.name}",
                 "-n", args.name, "-c", str(Path.cwd())]
    for key, value in environment.items():
        arguments.extend(["-e", f"{key}={value}"])
    if watch_key:
        # Finish writing the batch before sending its log path to the session.
        prelude = ("unset ORCA_AGENT_SESSION_ID ORCA_STRUCTURED_SESSION; "
                   f"exec {shlex.join(inner)} >> {shlex.quote(str(log))} 2>&1")
    else:
        pipe = shlex.quote(f"cat >> {shlex.quote(str(log))}")
        prelude = (f'{shlex.quote(str(Path(tmux).absolute()))} pipe-pane -o -t "$TMUX_PANE" {pipe} '
                   f'&& exec {shlex.join(inner)}')
    if binding:
        # A shared tmux server can retain a different Orca caller's environment.
        prelude = "unset ORCA_AGENT_SESSION_ID ORCA_TERMINAL_HANDLE ORCA_STRUCTURED_SESSION; " + prelude
    arguments.extend(["-P", "-F", "#{session_name}\t#{window_name}", "/bin/sh", "-c", prelude])
    # tmux treats a trailing semicolon as a command separator even in argv values.
    arguments = [value[:-1] + r"\;" if value.endswith(";") else value for value in arguments]
    if binding and "dispatch_id" in binding:
        print("ding: keep this Worker dispatch open for the exit wake. End the turn while waiting. "
              "ding retries while Orca confirms a busy turn prevented delivery.", file=sys.stderr)
    try:
        result = subprocess.run(arguments, capture_output=True, text=True, timeout=30)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("tmux launch timed out; task creation is unconfirmed; inspect tmux and run records before retrying") from exc
    if result.returncode:
        raise ValueError(f"tmux launch failed: {result.stderr.strip() or result.returncode}")
    print(f"ding: created ding-{args.name}/{args.name}; log: {log}; record: {record}")
    if kind in inbox.PREFIXES and inbox.listener(caller_id) is None:
        print("ding: the exit wake goes to this session's inbox; keep `ding inbox --wait` running as a background "
              "task to receive it", file=sys.stderr)
    return 0


def status_block(settings) -> str:
    """A status block saying work has started, in the kitchen's words."""
    names, separator = settings.status.fields, settings.roles.separator
    values = [settings.status.in_progress, *([settings.status.none] * (len(names) - 1))]
    return "\n".join(f"{name}{separator}{value}" for name, value in zip(names, values))


def show_claude(args) -> int:
    """`read`, `status`, `info`, and `rename` (agy) for a Claude Code or Antigravity session."""
    from dkitchen import agy
    session_id = inbox.bare(args.thread_id)
    kind = inbox.kind_of(args.thread_id) or inbox.session_kind(session_id)
    name = inbox.label(kind)
    if args.action == "rename":
        if kind == "agy":
            if not agy.available():
                raise ValueError(f"rename for Antigravity session {session_id} needs Antigravity ConversationService "
                                 "(run inside Antigravity Desktop SSH, or rename it in Antigravity itself)")
            agy.rename_conversation(session_id, args.name)
            if inbox.known(session_id):
                inbox._record(session_id, title=args.name)
            print(inbox.target(session_id, "agy"))
            return 0
        raise ValueError(f"rename works on Codex sessions only; rename the {name} session {session_id} "
                         f"in {name} itself")
    if not inbox.known(session_id):
        raise ValueError(f"no inbox or record for {name} session {session_id} on this host")
    entry = inbox.session(session_id)
    entry_kind = entry.get("kind") if entry.get("kind") in inbox.PREFIXES else kind
    name = inbox.label(entry_kind)
    if args.action in {"status", "info"}:
        status_data = inbox.status(entry)
        conv = agy.get_conversation(session_id) if entry_kind == "agy" else None
        if conv is not None:
            run_state = agy.conversation_run_state(conv)
            if run_state == "RUN_STATE_RUNNING":
                status_data["type"] = "active"
            if run_state:
                status_data["run_state"] = run_state
            status_data["archived"] = agy.conversation_archived(conv)
        if args.action == "status":
            print(json.dumps(status_data, ensure_ascii=False))
        else:
            info_data = inbox.describe(entry)
            info_data["status"] = status_data
            if entry_kind == "agy":
                info_data["name"] = agy.conversation_title(conv) or entry.get("title")
            print(json.dumps(info_data, ensure_ascii=False))
        return 0
    if entry_kind == "agy":
        reply = inbox.agy_last_reply(session_id, entry.get("app_data_dir"))
    else:
        if not entry.get("transcript_id"):
            raise NoFinalReply(f"no transcript recorded for {name} session {session_id}: "
                               "it records one when it first runs `ding inbox --wait`")
        reply = inbox.last_reply(entry["transcript_id"])
    if reply is None:
        hint = (" (ding reads Antigravity's internal transcript, whose place or format may have changed; "
                "read the reply in agy itself)" if entry_kind == "agy" else "")
        raise NoFinalReply(f"no assistant reply found in the transcript of {name} session {session_id}{hint}")
    print(reply_head(reply) if args.head else reply)
    return 0


def _parse_iso_timestamp(value: object) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.timestamp()


def recent_open_issues(repo: str, *, hours: float = 24, now: float | None = None) -> list[dict]:
    """Open issues (excluding PRs) created or updated within the last `hours` via `github.rest_get`."""
    from dkitchen import github

    moment = time.time() if now is None else float(now)
    cutoff = moment - hours * 3600.0
    items = github.rest_get(
        f"repos/{repo}/issues?state=open&per_page=50&sort=updated&direction=desc",
        ttl=0.0,
        timeout=15.0,
        now=moment,
    )
    if not isinstance(items, list):
        return []
    recent: list[dict] = []
    for issue in items:
        if not isinstance(issue, dict) or "pull_request" in issue or not isinstance(issue.get("number"), int):
            continue
        stamp = _parse_iso_timestamp(issue.get("updated_at") or issue.get("created_at"))
        if stamp is not None and stamp >= cutoff:
            recent.append(issue)
    return recent


def print_recent_open_issues(repo: str, *, hours: float = 24, exclude: int | None = None) -> None:
    """Print a compact 1-line-per-issue stderr list of recent open issues to prevent duplicate tickets."""
    try:
        issues = [issue for issue in recent_open_issues(repo, hours=hours) if issue["number"] != exclude]
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        print(f"ding: could not list recent open issues in {repo}: {exc}", file=sys.stderr)
        return
    if not issues:
        return
    print(f"ding: recent open issues in {repo} (last {hours:g}h):", file=sys.stderr)
    for issue in issues[:20]:
        title = " ".join(str(issue.get("title") or "").split())
        updated = str(issue.get("updated_at") or "")
        print(f"  #{issue['number']} {title} ({updated})", file=sys.stderr)
    if len(issues) > 20:
        print(f"  ... and {len(issues) - 20} more", file=sys.stderr)


def is_orca_executor(target: str) -> bool:
    if target.startswith(orca.CHAT_PREFIX):
        return True
    try:
        path = orca.executor_path(target)
    except ValueError:
        return False
    return path.is_symlink() or path.exists()


def show_executor(args, target: str) -> int:
    if args.action not in {"status", "info", "read"}:
        raise ValueError("Orca executors are read-only")
    thread = args.thread_id.removeprefix(orca.CHAT_PREFIX)
    issue = re.fullmatch(rf"({ISSUE_REPOSITORY})#([1-9][0-9]*)", target)
    if issue:
        repo, number = issue[1], int(issue[2])
    else:
        key = next((key for key in orca.executor_keys() if key[2] == thread), None)
        if not key:
            raise ValueError("Orca executor unknown: invalid local binding")
        repo, number, _ = key
    chat, = executor_checks(repo, number, [thread])
    if args.action == "read":
        if chat.state != "done" or not chat.reply:
            raise ValueError("Orca executor has no verified completed reply")
        print(reply_head(chat.reply) if args.head else chat.reply)
        return 0
    result = {"type": chat.state, "transport": "orca", "blocker": chat.blocker}
    if chat.worktree_missing:
        result["worktree_missing"] = True
    if args.action == "info":
        result = {"id": thread, "name": chat.name, "cwd": chat.cwd, "status": result}
        if (chat.state != "unknown" and (binding := orca._executor_record(orca.executor_path(thread)))
                and "dispatch_id" in binding):
            result["worker"] = {key: binding[key] for key in ("executor", "mode", "run_id", "task_id", "dispatch_id")}
    print(json.dumps(result, ensure_ascii=False))
    return 0


def outstanding_messages(row: dict) -> set[str]:
    # Worker completion covers the initial spec. Only separate handoffs have delivery IDs.
    outstanding = set() if "dispatch_id" in row else {row["client_message_id"]}
    with sent_log().open(encoding="utf-8") as events:
        for line in events:
            if row["session_id"] not in line:
                continue
            event = json.loads(line)
            if event.get("orca_binding", {}).get("session_id") != row["session_id"]:
                continue
            if (event.get("wait_state") == "done" and event.get("wait_outcome") == "success"
                    or event.get("wait_state") == "refused" and event.get("outcome") == "failed"):
                outstanding.discard(event["client_message_id"])
            else:
                outstanding.add(event["client_message_id"])
    return outstanding


def same_executor(row: dict, binding: dict) -> bool:
    if not isinstance(binding, dict) or row.get("shared_main") is not binding.get("shared_main"):
        return False
    pins = orca.EXECUTOR_FIELDS
    if "dispatch_id" in row or "dispatch_id" in binding:
        pins += orca.WORKER_FIELDS
        if "previous_dispatches" in row or "previous_dispatches" in binding:
            pins += orca.RECOVERY_FIELDS
    return all(key in row and key in binding and binding[key] == row[key] for key in pins)


def recover_executor(repo: str, number: int, dispatch: str | None) -> int:
    from dkitchen import orca_worker

    with dispatch_lock(repo, number):
        row = dispatch_record(repo, number)
        if not row or row["phase"] != "claimed" or row.get("mode") != "structured" or "dispatch_id" not in row:
            raise ValueError("Recovery requires a claimed structured Orca Worker")
        thread = row["thread_id"]
        path = orca.executor_path(thread)
        binding = orca._executor_record(path)
        if (not binding or not orca.valid_executor_fields(binding) or not same_executor(row, binding)
                or binding["pending"] or binding["released"] or binding["host"] != orca.local_host()
                or binding["cwd"] != binding["worktree_id"].partition("::")[2]):
            raise ValueError("Orca Worker binding is missing, mismatched, pending or released")
        owners = ticket_owners(repo, number)
        if (not isinstance(row.get("owners"), list) or owners != [*row["owners"], orca.CHAT_PREFIX + thread]
                or orca_owner_threads(repo, number, owners) != [thread] or ticket_state(f"{repo}#{number}") != "open"):
            raise ValueError("Recovery requires the original owner on the open ticket")
        if orca.conflicting_worker(binding):
            raise ValueError("Conflicting Orca Worker bindings")
        missing = orca.worker_worktree_missing(binding)
        if missing:
            _, runtime = orca.local_status()
        else:
            tree = orca_checkout(Path(binding["cwd"]))
            if (tree.get("shared_main") is not binding.get("shared_main")
                    or any(tree[key] != binding[key] for key in ("host", "worktree_id", "instance_id"))):
                raise ValueError("Cannot recover a different Orca worktree instance")
            runtime = tree["runtime_id"]
        if dispatch == binding["dispatch_id"] and "previous_dispatches" in binding:
            if orca.executor_status(repo, number, thread).state == "unknown":
                raise ValueError("Cannot verify the recovered Orca Worker")
            print(f"Already recovered {repo}#{number} on {dispatch}")
            return 0
        if binding.get("worktree_missing"):
            raise ValueError("This Worker was recovered for handback only")
        candidate = orca_worker.recover(binding, runtime, deadline=time.monotonic() + 10, worktree_missing=missing)
        successor = candidate["dispatch_id"]
        if missing:
            print("The registered worktree is missing. Recovery is for handback only.")
        if dispatch is None:
            routes = candidate["previous_dispatches"][len(binding.get("previous_dispatches", [])):]
            chain = " -> ".join(f"{r['dispatch_id']} ({r['task_id']})" for r in [*routes, candidate])
            print(f"{repo}#{number}: {chain}. No changes made.")
            print(f"Confirm the follow-up belongs to this ticket, then run ding recover {number} --dispatch {successor}")
            return 0
        if dispatch != successor:
            raise ValueError("Requested dispatch does not match the verified Orca follow-up")
        if missing:
            orca.worker_worktree_missing(candidate)
        else:
            orca._check_worktree(dict(candidate, runtime_id=runtime))
        if dispatch_record(repo, number) != row or orca._executor_record(path) != binding:
            raise ValueError("Orca Worker binding changed during recovery")
        save_dispatch(path, candidate)
        print(f"Recovered {repo}#{number} on {successor}. The Worker is still claimed.")
        return 0


def _check_lost_jobs(thread: str, expected: frozenset[str], locks: ExitStack) -> None:
    """Recheck the named runs immediately before recording handback, under the ticket lock."""
    jobs = [job for job in registered_runs(strict=True) if job["run_id"] in expected]
    if len(jobs) != len(expected) or {job["run_id"] for job in jobs} != expected:
        raise ValueError("Each --lost-job must name one registered run")
    for job in jobs:
        run_id = job["run_id"]
        if job["thread_id"] != thread:
            raise ValueError(f"Job {run_id} is not a lost job of this Worker")
        lock_stopped_job(job, locks)
        events, _ = _job_evidence(job, strict=True)
        if events:
            raise ValueError(f"Job {run_id} has a record. Only lost jobs can be acknowledged")


def lock_stopped_job(job: dict, locks: ExitStack) -> None:
    run_id = job["run_id"]
    lock = run_registry().parent / "run-locks" / f"{run_id}.lock"
    if not lock.is_file() or lock.is_symlink():
        raise ValueError(f"Cannot verify the lock for job {run_id}")
    locks.enter_context(writer(lock))
    pid = job["pid"]
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return
    # A reused PID is harmless when the new process is demonstrably not a ding wrapper.
    cmdline = Path(f"/proc/{pid}/cmdline")
    argv = [os.fsdecode(arg) for arg in cmdline.read_bytes().split(b"\0") if arg] if cmdline.is_file() else []
    if not argv or is_run_wrapper(argv) or process_command(argv)[0] == "dkitchen.ding":
        raise ValueError(f"Cannot confirm the wrapper for job {run_id} has stopped (PID {pid})")


def _report_lost_jobs(binding: dict) -> None:
    for job in binding.get("lost_jobs", ()):
        when = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(job["timestamp_ns"] // 1_000_000_000))
        print(f"Job {job['run_id']}: exit unknown. Acknowledged at {when}: {job['reason']}")


def release_executor(repo: str, number: int, *, failed: bool = False,
                     lost_jobs: tuple[str, ...] = (), ack_jobs: tuple[str, ...] = (), reason: str | None = None) -> int:
    """Record explicit operator handback. Keep the dispatch, session and worktree."""
    from dkitchen import copies, native_jobs

    requested = frozenset(lost_jobs)
    named = lost_jobs + ack_jobs
    if (len(set(named)) != len(named) or not all(map(orca._request_id, named))
            or bool(named) != (reason is not None) or reason is not None and not reason.strip()):
        raise ValueError("Use --lost-job or --ack-job once per run with a nonempty --reason")
    with dispatch_lock(repo, number), ExitStack() as locks:
        row = dispatch_record(repo, number)
        if not row or row["phase"] != "claimed" or not row.get("thread_id"):
            raise ValueError("No claimed Orca executor for this ticket")
        thread = row["thread_id"]
        path = orca.executor_path(thread)
        binding = orca._executor_record(path)
        if not binding or not orca.valid_executor_fields(binding) or not same_executor(row, binding):
            raise ValueError("Orca executor no longer matches this dispatch")
        if requested and "dispatch_id" not in binding:
            raise ValueError("--lost-job requires an Orca Worker")
        if ack_jobs and ("dispatch_id" not in binding or not binding["released"] or binding["pending"]):
            raise ValueError("--ack-job requires a released Orca Worker")
        previous = binding.get("lost_jobs", [])
        if binding["released"]:
            if ack_jobs and "failed_receipt" in binding:
                failed = True
            if failed != ("failed_receipt" in binding):
                raise ValueError("Release outcome differs from the recorded handback")
            if any(job["run_id"] in requested and job["reason"] != reason for job in previous):
                raise ValueError("Lost job acknowledgements differ from the recorded handback")
            requested = requested.difference(job["run_id"] for job in previous)
            if not requested and not ack_jobs:
                _report_lost_jobs(binding)
                print(f"Orca executor already released for {repo}#{number}")
                return 0
        if ack_jobs:
            owners = ticket_owners(repo, number)
            jobs, runs = native_jobs.propose(repo, number, thread, owners, ack_jobs, reason)
            status = inspect_ticket_owners(repo, number, None, owners=owners, accepting=requested, native_decisions=jobs)
        else:
            status = inspect_ticket_owners(repo, number, None, accepting=requested)
        if len(status.orca_owners) != 1 or status.orca_owners[0].thread_id != thread:
            raise ValueError("Orca executor no longer matches the ticket")
        chat = status.orca_owners[0]
        expected = None if binding["released"] else orca.HANDBACK_REQUIRED
        if chat.blocker != expected or ((requested or ack_jobs) and chat.state not in ("done", "failed")):
            raise ValueError(chat.blocker or "Orca executor changed during handback")
        if chat.state == "failed" and not failed:
            raise ValueError(f"Worker failed. To acknowledge failure, run ding release {number} --failed")
        if failed and (chat.state != "failed" or not chat.failed_receipt):
            raise ValueError("--failed requires a verified failed Worker")
        ready = replace(status, orca_owners=(replace(chat, blocker=None),))
        if blocker := copies._orca_close_blocker(repo, number, ready):
            raise ValueError(f"Cannot release Orca executor: {blocker}")
        if outstanding := outstanding_messages(row):
            raise ValueError("Check pending Orca messages with ding delivery ID: " + ", ".join(sorted(outstanding)))
        if ack_jobs:
            native_jobs.verify_stopped(runs, jobs, locks)
        if binding["released"]:
            # A legacy record may have been cleaned after release but before closure.
            checked = orca.executor_status(repo, number, thread, probe=True)
            current = orca._executor_record(path, probe=True)
        else:
            current, checked = orca.verified_claim(thread)
        if current != binding or checked != chat or dispatch_record(repo, number) != row:
            raise ValueError("Orca executor changed during handback")
        released = dict(binding, released=True)
        if requested:
            _check_lost_jobs(thread, requested, locks)
            additions = [{"run_id": job, "reason": reason, "timestamp_ns": time.time_ns()}
                         for job in lost_jobs if job in requested]
            released["lost_jobs"] = previous + additions
        if failed:
            released["failed_receipt"] = checked.failed_receipt
        if checked.worktree_missing:
            released["worktree_missing"] = True
        if not binding["released"] or requested:
            save_dispatch(path, released)
        if ack_jobs:
            native_jobs.save(repo, number, thread, jobs, ack_jobs)
            if not requested:
                return 0
        _report_lost_jobs(released)
        for run_id, code in status.restored_jobs:
            print(f"Job {run_id}: exit {code}. Receipt: {worker_job_record(run_id)}")
        for wake in status.missed_wakes:
            print(f"Job {wake.run_id}: exit {wake.exit_code}, wake {wake.reason}. Record: {wake.record}")
        outcome = "failed " if failed else ""
        print(f"Released {outcome}Orca executor for {repo}#{number}. Session and worktree records preserved.")
        return 0


def worker_signature(executor: str) -> str:
    session = inbox.provider_sessions(os.environ).get(executor)
    return f"{executor.capitalize()} session: {session}" if session else ""


def claim_orca(args, settings, repo: str, number: int, thread: str) -> int:
    from dkitchen import copies

    row = dispatch_record(repo, number)
    if (not row or row["phase"] not in {"sent", "claiming", "claimed"} or args.replace
            or settings.kitchen_repo() != repo or row.get("thread_id", thread) != thread):
        raise ValueError("No matching Orca executor dispatch to claim")
    path = dispatch_path(repo, number)
    worker = "dispatch_id" in row
    if worker and (not isinstance(row.get("brief"), str)
                   or row.get("brief_sha256") != route_pin({"brief": row["brief"]})
                   or args.deps_open is not None and args.deps_open != row.get("deps_open")):
        raise ValueError("Orca Worker assignment or dependency override changed")
    binding = orca.executor_binding(repo, number, thread, row)
    signature = worker_signature(row["executor"]) if worker else f"Codex session: {thread}"
    address = orca.executor_path(thread)
    cwd = Path.cwd().resolve()
    if copies.shared_main_checkout(cwd) is not binding.get("shared_main", False):
        raise ValueError("Orca executor must claim in its original Git checkout")
    owners = ticket_owners(repo, number)
    if row["phase"] == "sent":
        if address.exists() or address.is_symlink() or owners != row["owners"]:
            raise ValueError("Orca executor identity or ticket ownership has changed")
        if ticket_state(f"{repo}#{number}") != "open":
            raise ValueError("Cannot claim a closed ticket")
        override = dependency_note(settings, repo, number, row.get("deps_open") if worker else args.deps_open)
        marker = (f"Orca executor: worker {thread}\n" if worker else
                  f"Codex owner: {thread}\n\nCodex session: {thread}\nOrca executor: {thread}\n")
        if worker and signature:
            marker += signature + "\n"
        body = f"{status_block(settings)}\n\n" + (f"{override}\n\n" if override else "") + marker
        row.update(phase="claiming", thread_id=thread)
        save_dispatch(path, row)
        save_dispatch(address, dict(binding, pending=True))
        if not binding.get("shared_main"):
            copies.record(f"{repo}#{number}", cwd, "worktree", thread)
        post_owner(repo, number, body)
    else:
        # A lost gh response can only be resolved by reading the matching marker, never by posting again.
        if owners != [*row["owners"], orca.CHAT_PREFIX + thread]:
            raise ValueError("Cannot confirm the original Orca claim. Check the ticket before proceeding")
        current = json.loads(address.read_text(encoding="utf-8"))
        if current != binding and (row["phase"] == "claimed" or current != dict(binding, pending=True)):
            raise ValueError("Orca executor binding changed during claim")
    if row["phase"] != "claimed":
        save_dispatch(address, binding)
        save_dispatch(path, dict(row, phase="claimed"))
    if worker:
        print(f"ding: claimed {repo}#{number} as an Orca {row['executor']} Worker", file=sys.stderr)
        if signature:
            print(f"Sign every issue body or comment with the line `{signature}`.\n")
        print(row["brief"])
    else:
        print(f"ding: claimed {repo}#{number} as Orca Codex owner {thread}", file=sys.stderr)
        print(f"Sign every issue body or comment with the line `Codex session: {thread}`.")
    return 0


def post_owner(repo: str, number: int, body: str) -> str:
    result = subprocess.run(["gh", "issue", "comment", str(number), "--repo", repo, "--body-file", "-"],
                            input=body, capture_output=True, text=True, timeout=60, check=False)
    if result.returncode:
        raise ValueError(f"could not post the owner line: {result.stderr.strip() or result.returncode}")
    return result.stdout.strip()


def claim_task(args) -> int:
    """Post this session's owner line on a ticket, then say what to do next."""
    from dkitchen import config
    settings = config.load()
    chat = orca.in_orca() and os.environ.get("CODEX_THREAD_ID")
    caller = ("codex", chat) if chat else inbox.current_session()
    raw_ticket = args.ticket.strip() if isinstance(args.ticket, str) else args.ticket
    if isinstance(raw_ticket, str) and re.fullmatch(r"[1-9][0-9]*", raw_ticket):
        raw_ticket = f"#{raw_ticket}"
    target = normalize_target(raw_ticket, None)
    match = re.fullmatch(rf"({ISSUE_REPOSITORY})#([1-9][0-9]*)", target or "")
    if not match:
        raise ValueError("claim takes a ticket: 'NUMBER', '#NUMBER', OWNER/REPO#NUMBER, or the issue URL")
    repo, number = match[1], int(match[2])
    if settings.code_repositories and repo.lower() != settings.kitchen_repo().lower():
        raise ValueError(f"Tickets for this kitchen belong to {settings.kitchen_repo()}. "
                         f"Check the ticket before claiming {repo}#{number}")
    with dispatch_lock(repo, number):
        row = dispatch_record(repo, number)
        # A terminal Worker can also have a native provider identity. A missing local
        # state directory must never turn its bootstrap command into a native claim.
        if args.orca_worker and (not row or "executor" not in row or row.get("thread_id") != str(args.orca_worker)):
            raise ValueError("Missing or mismatched Orca Worker intent. Check the dispatch host and state directory")
        if row and "executor" in row:
            if not row.get("dispatch_id") or not row.get("thread_id"):
                raise ValueError("Unconfirmed Orca Worker dispatch. Check the existing intent")
            if args.orca_worker or chat or not args.replace:
                return claim_orca(args, settings, repo, number, row["thread_id"])
        if orca.current_worker():
            raise ValueError("An Orca Worker can claim only its dispatched ticket")
        if caller is None or caller[0] not in {"codex", "claude", "agy"}:
            raise ValueError("claim must run inside the executor's own session: a Codex session (CODEX_THREAD_ID), "
                             "a Claude Code session (CLAUDE_CODE_SESSION_ID), or an Antigravity session "
                             "(ANTIGRAVITY_CONVERSATION_ID)")
        kind, session_id = caller
        if chat:
            return claim_orca(args, settings, repo, number, session_id)
        if kind == "codex" and is_orca_executor(session_id):
            raise ValueError("Orca executors must claim inside their dispatched Chat")
        return claim_native(args, settings, repo, number, kind, session_id)


def claim_native(args, settings, repo: str, number: int, kind: str, session_id: str) -> int:
    from dkitchen import copies, native_jobs
    me = session_id if kind == "codex" else inbox.target(session_id, kind)
    owners = native_ticket_owners(repo, number, args.socket, replace=args.replace)
    others = [owner for owner in owners if owner["id"] != me]
    if others and not args.replace:
        named = ", ".join(f"{owner['id']} ({owner.get('name') or 'unnamed'})" for owner in others)
        raise ValueError(f"{repo}#{number} already has an executor that is still working: {named}; "
                         "pass --replace only when this session is taking the ticket over")
    override = dependency_note(settings, repo, number, args.deps_open)
    label = {"codex": "Codex", "claude": "Claude", "agy": "Agy"}[kind]
    body = (f"{status_block(settings)}\n\n" + (f"{override}\n\n" if override else "")
            + f"{label} owner: {session_id}\n\n{label} session: {session_id}\n")
    url = post_owner(repo, number, body)
    native_jobs.note_claim(me, repo, number)
    if kind in inbox.PREFIXES:
        inbox.note_claim(session_id, kind=kind, ticket=f"{repo}#{number}", cwd=os.getcwd())
    copies.register_worktree(f"{repo}#{number}", Path.cwd(), session_id)
    print(f"ding: claimed {repo}#{number} as {label} owner {session_id}: {url}", file=sys.stderr)
    print(f"Sign every issue body or comment you post with the line `{label} session: {session_id}`.")
    if kind in inbox.PREFIXES:
        print("Next: run `ding inbox --wait` as a background task, on its own (no &, no redirection, nothing "
              "chained before it). Messages and task-exit wakes for this ticket arrive through it. When it wakes "
              "you, start it again at once, then handle what it printed; keep it running whenever you are working.")
    else:
        print("Next: nothing; ding delivers messages to this Codex session directly.")
    return 0


def status_fields(value: str) -> tuple[str, ...]:
    fields = tuple(field.strip() for field in value.split(","))
    if not all(fields):
        raise argparse.ArgumentTypeError("must be comma-separated nonempty field names")
    return fields


class _VersionAction(argparse.Action):
    def __init__(self, option_strings, dest=argparse.SUPPRESS, default=argparse.SUPPRESS,
                 help="show program's version number and exit"):
        super().__init__(option_strings=option_strings, dest=dest, default=default, nargs=0, help=help)

    def __call__(self, parser, namespace, values, option_string=None):
        from importlib import metadata
        try:
            installed = metadata.version("dkitchen")
        except metadata.PackageNotFoundError:
            installed = "unknown"
        parser._print_message(f"ding {installed}\n", sys.stdout)
        parser.exit()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="ding", description=__doc__)
    parser.add_argument("--version", action=_VersionAction)
    commands = parser.add_subparsers(dest="action", required=True)
    sub = commands.add_parser("delivery", help="Check one Codex or Orca Bot message by client ID without resending")
    sub.add_argument("message_id", type=UUID)
    sub.add_argument("--record", type=Path, help="Job exit record (default: the send log)")
    sub.add_argument("--socket", help="Existing local App Server Unix socket path")
    sub = commands.add_parser("new", help="Dispatch a native executor or an Orca Worker")
    sub.add_argument("--via", choices=("auto", "native", "orca"),
                     help="Override [executor] via (default: auto). A verified standing Orca Bot dispatches "
                          "a Worker. Callers outside Orca dispatch natively. Other Orca callers must choose.")
    sub.add_argument("--cwd", help="Existing directory for Codex or agy tmux. Orca needs the exact root of a local "
                                   "Git checkout. Use shared main for runs and a dedicated linked worktree for edits.")
    sub.add_argument("--name", help="Session title (required for Codex and Orca). With --issue or --parent, "
                                    "filled into the [sessions] name template.")
    sub.add_argument("--executor", choices=("codex", "claude", "agy"),
                     help="Executor kind for this dispatch (default: [executor] default in .dkitchen.toml, else codex); "
                          "native claude implies --print")
    sub.add_argument("--model", help="With --executor agy: model ID (default: [executor] agy_model in .dkitchen.toml)")
    sub.add_argument("--project", help="With --executor agy: Antigravity Desktop projectId "
                                       "(default: [executor] agy_project, else $ANTIGRAVITY_PROJECT_ID)")
    sub.add_argument("--print", action="store_true",
                     help="Check ownership and print the full first message; create no session")
    owned = sub.add_mutually_exclusive_group()
    owned.add_argument("--issue", type=int, help="Ticket this session owns: formats --name with the [sessions] "
                                                 "name template and asks the session to run `ding claim`; "
                                                 "refused while another unarchived session owns it")
    owned.add_argument("--parent", type=int, help="First open a sub-ticket of this ticket for the run, then own it "
                                                  "as with --issue")
    sub.add_argument("--title", help="With --parent: the sub-ticket's title (default: --name)")
    sub.add_argument("--replace", action="store_true", help="With --issue: take over a ticket another session owns")
    sub.add_argument("--deps-open", metavar="REASON",
                     help="Go ahead although a ticket on the ticket's dependency line is still open, and leave "
                          "REASON on the ticket")
    sub.add_argument("--show-recent", action="store_true",
                     help="Print open issues created or updated in the last 24h on stderr before creating a session")
    message = sub.add_mutually_exclusive_group(required=True)
    message.add_argument("--message", help="First message text, or '-' to read stdin")
    message.add_argument("--message-file", help="UTF-8 file holding the first message")
    sub.add_argument("--socket", help="Existing local App Server Unix socket path")
    board = commands.add_parser("board", help="List sessions, run states, and local unwrapped tasks")
    board.add_argument("--all", action="store_true", help="Include all non-archived sessions")
    board.add_argument("--status", action="store_true", help="Show the latest executor comment status block")
    board.add_argument("--no-issue-lookup", action="store_true",
                       help="Attribute tickets only from [sessions] name; skip GitHub ownership and ready-to-close lookups")
    board.add_argument("--no-head", action="store_true",
                       help="Leave the HEAD column empty; skip transcript reads and final-reply RPCs")
    board.add_argument("--status-fields", type=status_fields,
                       help="Comma-separated field names that open a status block (default: $DING_STATUS_FIELDS, "
                            f"then [status] fields in .dkitchen.toml, then '{STATUS_FIELDS}')")
    board.add_argument("--socket", help="Existing local App Server Unix socket path")
    board.add_argument("--min-age", type=nonnegative_number, default=600,
                       help="Minimum age in seconds for the local unwrapped process audit (default: 600)")
    board.add_argument("--min-cpu", type=nonnegative_number, default=10,
                       help="Minimum lifetime CPU percent per core outside tmux panes (default: 10)")
    send_parser = None
    for action, summary in (("read", "Print a session's latest final reply"),
                            ("status", "Print a session's App Server status as JSON"),
                            ("info", "Print a session's ID, name, working directory, and status as JSON"),
                            ("rename", "Change a session's name without starting a model turn"),
                            ("send", "Send a message to a session"),
                            ("run", "Run a command and message a session when it exits"),
                            ("launch", "Run a command in a new tmux session and wake this session when it exits")):
        sub = commands.add_parser(action, help=summary)
        if action == "launch":
            sub.add_argument("--skip-preflight", metavar="REASON", help="Skip the repository preflight and record why")
            sub.add_argument("--no-progress", metavar="REASON",
                             help="The task has no progress file; exempts [launch] require's progress and records why")
            sub.add_argument("name", help="Name of the dedicated ding-NAME tmux session and its first window")
        elif action == "send":
            send_parser = sub
            sub.add_argument("target_or_message", nargs="?", metavar="TARGET",
                             help="Target (UUID, claude:<id>, agy:<id>, name, '#NUMBER', OWNER/REPO#NUMBER, or URL), or message when --issue/--role is given")
            sub.add_argument("positional_message", nargs="?", metavar="MESSAGE",
                             help="Optional message text (alternative to --message / --message-file)")
            target = sub.add_mutually_exclusive_group()
            target.add_argument("--issue", type=int, help="Issue's latest owner line, or its unique Codex session")
            target.add_argument("--role", metavar="NAME",
                                help="Standing role held by a session (`ding role take NAME`), aliases included")
        else:
            target = sub.add_mutually_exclusive_group(required=True)
            target.add_argument("thread_id", nargs="?", help="Session UUID, claude:<id>, agy:<id>, exact name, '#NUMBER', OWNER/REPO#NUMBER, or GitHub issue/pull URL")
            target.add_argument("--issue", type=int, help="Issue's latest owner line, or its unique Codex session")
            if action != "rename":
                target.add_argument("--role", metavar="NAME",
                                    help="Standing role held by a session (`ding role take NAME`), aliases included")
        sub.add_argument("--socket", help="Existing local App Server Unix socket path")
        if action == "read":
            sub.add_argument("--head", action="store_true", help="Print only the first paragraph of the final reply")
        if action == "rename":
            sub.add_argument("--name", required=True, help="New session name, preserved exactly as supplied")
        if action in {"send", "run", "launch"}:
            message = sub.add_mutually_exclusive_group(required=action == "run")
            message.add_argument("--message", help="Message text, or '-' to read stdin")
            message.add_argument("--message-file", help="UTF-8 message file")
            sub.add_argument("--from", dest="sender", help="Prefix the message with '[from NAME]' on its own line")
        if action == "send":
            sub.add_argument("--steer", action="store_true",
                             help="If the session is busy, insert the message into its current turn instead of queueing it")
            sub.add_argument("--supersede", action="store_true",
                             help="First delete this --from sender's earlier messages still queued for the session")
            sub.add_argument("--interrupt", action="store_true",
                             help="First stop the session's current turn; only when that work is known to be obsolete")
            sub.add_argument("--allow-no-listener", action="store_true",
                             help="Exit 0 with inbox_queued when an inbox-backed session has no live listener (default: exit 3)")
        if action == "run":
            sub.add_argument("--watch-log", help=argparse.SUPPRESS)
            sub.add_argument("--launch-socket", help=argparse.SUPPRESS)
            sub.add_argument("--orca-pin", help=argparse.SUPPRESS)
            sub.add_argument("--native-pin", help=argparse.SUPPRESS)
        if action in {"run", "launch"}:
            sub.add_argument("--record", required=action == "run", help="Append-only local exit/notification JSONL")
            sub.add_argument("--progress", help="The task's progress.json (progress-v1), shown by `ding board`")
            sub.add_argument("--expect-hours", type=positive_number, metavar="H",
                             help="Hours the task should take; `ding watch` wakes the orchestrator once it runs "
                                  "past [watch] overrun_factor x H")
            sub.epilog = ("Task command follows --, for example: launch NAME -- python task.py" if action == "launch" else
                          "Task command follows --, for example: run UUID --message TEXT --record exit.jsonl -- python task.py")
    sub = commands.add_parser("recover", help="Verify a structured Orca Worker's latest follow-up",
                              description="Preview the Orca follow-up chain on the dispatch host. Check that it continues "
                                          "the ticket before confirming its Dispatch ID. This keeps the Worker claimed.")
    sub.add_argument("ticket", type=int, metavar="N", help="Ticket number in this kitchen")
    sub.add_argument("--dispatch", metavar="ID", help="Confirm this exact successor. Omit to preview without changes.")
    sub = commands.add_parser("release", help="Record handback of an idle Orca executor after checking its jobs and messages")
    sub.add_argument("ticket", type=int, metavar="N", help="Ticket number in this kitchen")
    sub.add_argument("--failed", action="store_true", help="Acknowledge a verified failed Worker without claiming success")
    sub.add_argument("--lost-job", action="append", default=[], metavar="RUN_ID",
                     help="Acknowledge one missing Worker job record. Repeat for each lost job")
    sub.add_argument("--ack-job", action="append", default=[], metavar="RUN_ID",
                     help="Acknowledge a stopped native successor job after Worker handback. Repeat for each job")
    sub.add_argument("--reason", help="Explain the independent evidence for the named jobs")
    sub = commands.add_parser("claim", help="Post this session's owner line on a ticket and print the next step",
                              description="The executor posts its owner marker with a status block. "
                                          "An Orca Worker must claim from the dispatched worktree.")
    sub.add_argument("ticket", help="'NUMBER', '#NUMBER', OWNER/REPO#NUMBER, or the issue URL")
    sub.add_argument("--orca-worker", type=UUID, help="Expected local executor ID supplied by the Worker assignment")
    sub.add_argument("--replace", action="store_true", help="Take over a ticket another working session owns")
    sub.add_argument("--deps-open", metavar="REASON",
                     help="Claim although a ticket on the ticket's dependency line is still open, and put REASON "
                          "in the claim comment")
    sub.add_argument("--socket", help="Existing local App Server Unix socket path")
    sub = commands.add_parser("own", help="Record a copy a tool made for a ticket, so `ding close` removes it",
                              description="Registers PATH, a directory or git worktree made for the ticket, on this "
                                          "machine. `ding claim` already registers the executor's own worktree.")
    sub.add_argument("path", help="Existing directory, not a symbolic link or a main checkout")
    sub.add_argument("--ticket", type=int, required=True, metavar="N", help="Ticket that owns the copy")
    sub = commands.add_parser("close", help="Close a ticket, archive idle owners, and remove registered copies",
                              description="Checks ticket history first. Orca executors require a verified handback "
                                          "and keep all sessions and copies. For native tickets, archives idle "
                                          "Codex and Antigravity owners, then removes what `ding claim` and `ding own` "
                                          "registered for it unless an owner is actively working or Codex owners cannot "
                                          "be verified across App Server sockets: a worktree with `git worktree remove` "
                                          "(never --force: a dirty one is kept), a registered directory with a "
                                          "recursive delete. Unregistered paths are never touched.")
    sub.add_argument("ticket", type=int, metavar="N")
    sub.add_argument("--comment", help="Comment to leave when closing")
    sub.add_argument("--dry-run", action="store_true", help="Print what would be closed and removed; change nothing")
    sub.add_argument("--socket", help="Existing local App Server Unix socket path")
    sub = commands.add_parser("ready", help="Check for claimable Orca mail without reading GitHub or claiming it",
                              description="Exit 0 for ready, 1 for healthy idle, 2 for errors or a stopped idle watch.")
    sub.add_argument("--role", required=True, metavar="NAME")
    sub.add_argument("--generation", type=int, help="Require this role generation")
    sub = commands.add_parser("inbox", help="Read Claude Code, agy or Orca Bot messages",
                              description="Messages ding sends to a Claude Code or Antigravity (agy) session wait in "
                                          "its inbox. Keep `ding inbox --wait` running as a background task: it exits "
                                          "when messages arrive, which wakes the session; start it again after handling them. "
                                          "In a registered Orca Bot owner Home Chat, `ding inbox` claims a JSON batch for the role.")
    sub.add_argument("session", nargs="?", help="Session id (claude:<id>, agy:<id>, or bare id; default: the calling session)")
    sub.add_argument("--role", help="Orca Bot role to claim for or acknowledge")
    sub.add_argument("--generation", type=int, help="Require this role generation when claiming")
    sub.add_argument("--receipt", help="Verified external result reference for --ack")
    reading = sub.add_mutually_exclusive_group()
    reading.add_argument("--review", metavar="BATCH", help="Mark a claim before attempting an external action once")
    reading.add_argument("--claim", action="store_true", help="Claim queued messages for --role as one JSON batch")
    reading.add_argument("--resume", metavar="BATCH", help="Show an open batch again, without claiming new messages")
    reading.add_argument("--ack", metavar="BATCH", help="Acknowledge a batch after handling its messages")
    reading.add_argument("--wait", action="store_true", help="Wait for a message; hold the session's listener lock")
    reading.add_argument("--all", action="store_true", help="Print every message, read or not, and mark nothing")
    sub = commands.add_parser("relay", help="Send a message to a ticket's executor, then leave it on the ticket")
    sub.add_argument("ticket", type=int, help="Ticket number in this repository")
    message = sub.add_mutually_exclusive_group(required=True)
    message.add_argument("--message", help="What the executor receives, or '-' to read stdin")
    message.add_argument("--message-file", help="UTF-8 message file")
    sub.add_argument("--comment", help="Ticket comment (default: the message itself)")
    sub.add_argument("--no-comment", action="store_true", help="Send only; leave no ticket comment")
    sub.add_argument("--to", help="Executor session id or name, when the ticket has no owner line")
    sub.add_argument("--queue", action="store_true",
                     help="Queue behind the executor's current turn and keep earlier queued relays "
                          "(default: insert into the current turn and delete them)")
    sub.add_argument("--interrupt", action="store_true",
                     help="First stop the executor's current turn; only when that work is known to be obsolete")
    sub.add_argument("--socket", help="Existing local App Server Unix socket path")
    sub = commands.add_parser(
        "review", help="Record a review verdict on the PR HEAD, or a verdict on a ticket's run stage",
        usage="%(prog)s PR SHA {pass,changes} [--ticket N] --body-file FILE\n"
              "       %(prog)s --ticket N {pass,changes} --body-file FILE",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description="With PR SHA: post a review comment and success/failure commit status using [merge] review_check.\n"
                    "In a shared code repo (shared = true), the PR is left alone: add --ticket N, the ticket whose\n"
                    "PR line names the PR, and the verdict is posted there as below, with a line naming the HEAD.\n"
                    "When the kitchen lives in its own repo, the comment is refused, with no status written, if it\n"
                    "carries kitchen internals as `ding pr` would refuse them; --ticket N then names the ticket whose\n"
                    "PR line names the PR, and a bare #N may cite the code issues it records.\n"
                    "With --ticket N: post a verdict on a run stage of ticket N (a PR number is refused). The\n"
                    "file's line 1 must start with the verifier's signature; the comment adds [review] verdict_pass\n"
                    "or verdict_changes as line 2, and on changes a handoff to the ticket's design line (named in its\n"
                    "first lines or its parent's; default: the designer), which wakes the orchestrator's watch and\n"
                    "that designer's. Then [review] notify goes to the ticket's executor ('#N') with `ding send`;\n"
                    "no_listener counts as queued. A failed notification exits 1, and the comment stays. stdout is\n"
                    "only the comment URL.",
        epilog="examples:\n"
               "  ding review 12 3f2a9c1e pass --body-file review.md\n"
               "  ding review --ticket 42 changes --body-file verdict.md   # verdict.md opens with 'Verifier: '")
    sub.add_argument("words", nargs="+", metavar="PR SHA VERDICT",
                     help="PR number, reviewed HEAD (full SHA or prefix), and pass or changes; with --ticket, only the verdict")
    sub.add_argument("--ticket", type=int, help="Ticket whose run stage was verified, instead of a PR; with PR SHA, the ticket whose code issues the text may cite")
    sub.add_argument("--body-file", required=True, type=Path, help="UTF-8 review text")
    sub.add_argument("--repo", help="Target PR repository OWNER/REPO (overrides configured code repo)")
    sub = commands.add_parser("merge", help="Merge a reviewed PR at the reviewed HEAD",
                              description="Merge only at the reviewed HEAD into the default branch. With [merge] review_check set, "
                                          "require that review status on the HEAD. In .dkitchen.toml, [merge] required_checks = [\"ci\"] "
                                          "requires success on that exact HEAD. Default: [] (no check gate). "
                                          "Missing, pending, failed, neutral or skipped checks refuse immediately; "
                                          "there is no bypass flag. Refuses PRs or linked tickets carrying [merge] hold_label "
                                          "(default 'hold-merge') or unacknowledged post-review actionable rulings (--ack-ruling). "
                                          "With [merge] refresh = \"CMD {pr} --base {tip}\", CMD then "
                                          "runs in the repo root and must validate against {tip}: a nonzero exit refuses, and it runs again (at most 3 times) while the "
                                          "default branch moves.")
    sub.add_argument("pr", type=int, help="PR number")
    sub.add_argument("sha", help="The HEAD that was reviewed (full or prefix)")
    sub.add_argument("--repo", help="Target PR repository OWNER/REPO (overrides configured code repo)")
    sub.add_argument("--ack-ruling", action="store_true",
                     help="Proceed despite post-review actionable rulings on linked ticket(s)")
    sub = commands.add_parser("log", help="Post an entry to the orchestrator log ticket",
                              description="Post a signed, UTC-stamped entry to the orchestrator log ticket. With [log] issue "
                                          "set, --issue N for any other ticket is refused (use `gh issue comment` for a note on "
                                          "a work ticket, or `ding relay --comment` when its executor should hear it too) unless --force is given. An entry with no items and nothing "
                                          "pending is not posted; ding says so on stderr and exits 0.")
    sub.add_argument("--item", action="append", required=True, help="One automatic action; repeat for more")
    sub.add_argument("--pending", action="append", default=[], help="One matter waiting for the user; repeat for more")
    sub.add_argument("--issue", type=int, help="Orchestrator log ticket (default: [log] issue in .dkitchen.toml); "
                                               "refused when it differs from [log] issue, unless --force")
    sub.add_argument("--force", action="store_true", help="Log to a ticket other than [log] issue")
    sub = commands.add_parser("night", help="Open, show, or close night orders on the orchestrator log ticket",
                              description="Open, show, or close night orders on [log] issue. Reads only that ticket's "
                                          "comments, starting with the most recent; writes only comments; calls no model. "
                                          "Headings come from [night] in .dkitchen.toml, with English defaults.")
    night_commands = sub.add_subparsers(dest="night_action", required=True)
    opening = night_commands.add_parser("open", help="Post orders until a time; refuse existing open orders unless --replace")
    opening.add_argument("--until", required=True, help="Future ISO time with timezone, e.g. 2026-10-31T08:00:00Z; orders expire then")
    opening.add_argument("--body-file", type=Path, required=True, help="UTF-8 file containing the user's verbatim reply and numbered orders")
    opening.add_argument("--replace", action="store_true", help="Close existing open orders before posting new ones")
    night_commands.add_parser("show", help="Print open orders and their link, or 'no night orders open' (exit 0)")
    night_commands.add_parser("close", help="Post a closing line for the open orders; expired orders are already closed")
    sub = commands.add_parser("waits", help="List overdue waits on roles or the user, oldest first",
                              description="List each open ticket's latest executor comment waiting on a configured "
                                          "role or the user, with no later reply from that role. Uses watch's "
                                          "aliases, width normalization, longest-name matching, and paused-state exclusion. "
                                          "With [merge] review_check, also list PR readiness and review:<NAME> waits. "
                                          "A wait naming only the ticket's own PRs (PR #N, PRN or a /pull/ link), all merged or "
                                          "closed, drops its orchestrator, verifier and review:<NAME> rows; another "
                                          "ticket's finished PR is noted instead. "
                                          "Then a 'stalled:' section lists lines that name no wait (--stalled-hours). "
                                          "Read-only; calls no model; exits 0 even when empty.")
    sub.add_argument("--for", dest="role", type=str.strip, metavar="NAME", help="Keep only waits on NAME or its aliases")
    sub.add_argument("--minutes", type=float, help="Nonnegative finite threshold (default: [watch] design_answer_minutes)")
    sub.add_argument("--stalled-hours", type=nonnegative_number, default=48,
                     help="List open draft PRs, and in-progress tickets whose status names no wait, not updated for "
                          "this long, under 'stalled:' (default: 48; 0 disables)")
    sub.add_argument("--json", action="store_true", help="Print a JSON array instead of one line per wait; "
                                                         "stalled items carry \"kind\": \"stalled\"")
    sub = commands.add_parser("watch", help="Wait for GitHub activity the orchestrator must handle, then exit",
                                description="Wait for GitHub activity the orchestrator must handle, print it, and exit. "
                                            "In a registered Orca Bot owner Home Chat, `ding watch` waits for inbox readiness "
                                            "and prints ORCA_INBOX_READY. "
                                            "With --for NAME, watch executor comments waiting on that role, design requests, and explicit handoffs. "
                                            "[roles.aliases] adds equivalent names; bracket/colon width is normalized. "
                                            "Configure [status] paused to suppress role wakes for paused executors. "
                                            "Idle/stale checks ignore status labels older than the executor comment; "
                                            "awaiting-user still suppresses them. The orchestrator checks unanswered designer/verifier "
                                            "requests after [watch] design_answer_minutes (default 30; 0 disables it). "
                                            "With [merge] review_check, also watch PR readiness and review:<NAME> labels. "
                                            "[watch] unrouted_wait_minutes (default 30; 0 disables) reminds of unknown-role waits. "
                                            "[watch] executor_listener_minutes (default 30; 0 disables) reports in-progress Claude Code "
                                            "executors that have run no `ding inbox --wait` that long. "
                                            "[watch] stale_minutes (default 30; 0 disables) reports a `ding launch --progress` job "
                                            "whose progress stopped moving, and [watch] overrun_factor (default 1.5; 0 disables) "
                                            "one that runs past that multiple of its `--expect-hours`. "
                                            "Stdout /dev/null is refused with exit 3 before polling; pipes and files are allowed. "
                                            "Read-only; calls no model.")
    sub.add_argument("--for", dest="role", type=str.strip, metavar="NAME",
                     help="Wake on requests, explicit mentions or review:<NAME> labels, even for an unconfigured NAME; skip issue labels, newly opened PR events and stale/idle checks")
    sub.add_argument("--via", choices=["orca-bot"], help="Queue GitHub activity in this Bot role's inbox")
    sub.add_argument("--until-ready", action="store_true",
                     help="In the Bot's owner Home Chat, print ORCA_INBOX_READY and exit when mail is queued. "
                          "Use with --via orca-bot and --generation, without --background")
    sub.add_argument("--generation", type=int, help="Require this role generation with --until-ready")
    sub.add_argument("--background", action="store_true", help="Start a detached Bot watch or a native Codex tmux watch")
    sub.add_argument("--stop", action="store_true", help="Request a graceful stop for this Bot watch")
    sub.add_argument("--bot-worker", help=argparse.SUPPRESS)
    sub.add_argument("--socket", help="Codex App Server Unix socket for --background")
    sub.add_argument("--watch-worker", action="store_true", help=argparse.SUPPRESS)
    sub.set_defaults(record=None, message=None, message_file=None, sender=None)
    sub.add_argument("--state", type=Path, help="JSON file holding the last reported time "
                                                  "(default: ~/.local/state/ding/watch/OWNER-REPO[.for-NAME].json)")
    sub.add_argument("--since", help="Start time for the first run (ISO, UTC; default: now)")
    sub.add_argument("--skip-issue", type=int, action="append", default=[],
                       help="Ticket to ignore; the orchestrator log ticket is always ignored")
    sub.add_argument("--checkout", type=Path, help="Checkout where `ding board` lists ticket sessions (default: this repository)")
    sub.add_argument("--interval", type=float, default=30, help="Seconds between polls (default: 30)")
    sub.add_argument("--settle", type=float, default=300, help="After the first trigger, seconds to wait to batch more (default: 300)")
    sub.add_argument("--stale-hours", type=float, default=6, help="Executor silence that counts as stale (default: 6)")
    sub.add_argument("--stale-every", type=float, default=3600, help="Seconds between stale checks (default: 3600)")
    sub.add_argument("--stalled-hours", type=nonnegative_number, default=48,
                     help="Orchestrator only: on the stale check, report each open draft PR and each in-progress "
                          "ticket naming no wait not updated for this long, once a day (default: 48; 0 disables)")
    sub.add_argument("--max-errors", type=int, default=10, help="Consecutive failed polls before exiting (default: 10)")
    sub = commands.add_parser(
        "pr", help="Open a PR in the code repo from the current branch and record it on the ticket",
        usage="%(prog)s TICKET --title T --body-file F [--draft] [--base B] [--approval URL] [--from ROLE]\n"
              "       %(prog)s TICKET --ready N [--approval URL] [--from ROLE]",
        description="Open a PR in the code repo from the current branch, which origin must already hold at HEAD, "
                    "then comment `PR: owner/code#N` on the ticket in the kitchen repo; that line ties the PR to "
                    "the ticket. With --ready N, mark the ticket's PR N ready for review. When the kitchen lives in "
                    "its own repo, the title and body are refused if they carry role or session signatures, a status "
                    "block, the kitchen repo's name, or a bare #N other than a code issue the ticket records. In a "
                    "shared code repo, a PR that is not a draft, and --ready, need --approval: a user decision on the "
                    "ticket or the night orders open now. The comment is signed by --from ROLE, else by this "
                    "executor session.")
    sub.add_argument("ticket", type=int, help="The ticket the PR belongs to, in the kitchen repo")
    sub.add_argument("--title", help="PR title")
    sub.add_argument("--body-file", type=Path, help="UTF-8 PR body, written as the contribution guide says")
    sub.add_argument("--draft", action="store_true", help="Open it as a draft")
    sub.add_argument("--base", help="Base branch (default: the code repo's default branch)")
    sub.add_argument("--ready", type=int, metavar="N", help="Mark the ticket's PR N ready for review instead")
    sub.add_argument("--approval", metavar="URL", help="Link to the user decision or open night orders that allow it")
    sub.add_argument("--from", dest="sender", metavar="ROLE", help="Sign the ticket comment as this role")
    sub = commands.add_parser(
        "code-issue", help="Open an issue in the code repo and record it on the ticket",
        description="Open an issue in the code repo in the user's name, then comment `Code issue: owner/code#N` on the "
                    "ticket. The text is checked as `ding pr` checks it, and in a shared code repo it needs --approval: "
                    "a user decision on the ticket or the night orders open now.")
    sub.add_argument("ticket", type=int, help="The ticket it comes from, in the kitchen repo")
    sub.add_argument("--title", required=True, help="Issue title")
    sub.add_argument("--body-file", required=True, type=Path, help="UTF-8 issue body")
    sub.add_argument("--approval", metavar="URL", help="Link to the user decision or open night orders that allow it")
    sub.add_argument("--from", dest="sender", metavar="ROLE", help="Sign the ticket comment as this role")
    sub = commands.add_parser("kitchen", help="Show which kitchen this directory belongs to, or link one on this machine",
                              description="ding kitchen: print the kitchen this directory belongs to, its kitchen "
                                          "and code repos, and how it was found. ding kitchen link CODE_CHECKOUT: run "
                                          "in a kitchen checkout whose .dkitchen.toml sets code or code_repositories, to record on "
                                          "this machine where the kitchen and the code repo's checkout are, so "
                                          "`ding` run anywhere in the code repo or its worktrees finds the kitchen. "
                                          "The registry is $XDG_CONFIG_HOME/dkitchen/kitchens.toml "
                                          "(default ~/.config/dkitchen/kitchens.toml).")
    sub.add_argument("words", nargs="*", metavar="[link CODE_CHECKOUT]")
    sub = commands.add_parser("role", help="Record or print which session holds each role, by session id",
                              description="ding role: list every role with a holder (role, kind, id, status, since). "
                                          "ding role NAME: print only NAME's holder id; exit 1 when nobody holds it. "
                                          "ding role NAME --to: print the `ding send` target that reaches the holder "
                                          "(claude:<id>, agy:<id>, orca-bot:<id>, or Codex thread id). "
                                          "ding role take NAME: record this session as NAME's holder; run it inside "
                                          "that session. NAME is the orchestrator, a designer line, or the verifier, aliases included. "
                                          "Records are per repository, on this host, under "
                                          "~/.local/state/ding/roles/OWNER-REPO.jsonl.")
    sub.add_argument("words", nargs="*", metavar="[take] NAME")
    sub.add_argument("--via", choices=["orca-bot"], help="Take this role from an Orca Bot owner Home Chat")
    sub.add_argument("--bot", help="Bot id or unique display name, with --via orca-bot")
    sub.add_argument("--to", action="store_true", help="Print the `ding send` target that reaches NAME's holder "
                                                       "(claude:<id>, agy:<id>, orca-bot:<id>, or Codex thread id)")
    sub = commands.add_parser(
        "rule", help="Post the designer's ruling on a ticket after checking it, and tell a session",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description="Post a designer ruling as a ticket comment (or, with --edit-body, as the ticket's new body).\n"
                    "Before anything is sent it checks that:\n"
                    "  - the draft's line 1 starts with a configured designer signature and line 2 with the type label\n"
                    "    and one of the allowed types ([roles] and [rule] in .dkitchen.toml; comments only);\n"
                    "  - `ding check-refs` finds no wrong reference in it;\n"
                    "  - with --reply-to, no comment came after the one answered (--force posts anyway); without\n"
                    "    it, the time and first line of the latest comment are shown as a hint;\n"
                    "  - with --edit-body, the ticket body still equals the --base file.\n"
                    "Then it posts with gh. stdout is only the URL gh returns; everything else goes to stderr.\n"
                    "Then it sends the [rule] notify message (default: '#N answered, see the ticket URL') plus the\n"
                    "draft's first line: to the --notify session, or, for a comment whose type is among\n"
                    "[rule] notify_types (default: the first type), to the ticket's executor ('#N') unless\n"
                    "--no-notify is given. A failed notification is reported, exits 1, and the comment stays.",
        epilog="examples:\n"
               "  ding rule 42 reply.md --reply-to https://github.com/o/r/issues/42#issuecomment-123 --notify '#42'\n"
               "  gh api repos/o/r/issues/42 --jq .body > base.md   # take the baseline, edit a copy, then:\n"
               "  ding rule 42 new-body.md --edit-body --base base.md\n"
               "  ding rule 42 reply.md --notify-role Orchestrator   # an actionable ruling meant for the orchestrator\n"
               "--notify takes what `ding send` takes: a Codex session (UUID, name), claude:<id>, agy:<id>, '#N', or\n"
               "a ticket URL, which also reaches a Claude Code executor's inbox; --notify-role takes a standing role.\n"
               "A SendMessage address (uds:, bridge:, did:) is refused before posting; use --notify-role instead.")
    sub.add_argument("ticket", type=int, help="Ticket number")
    sub.add_argument("draft", help="Draft file (UTF-8): the comment, or with --edit-body the new ticket body")
    sub.add_argument("--reply-to", help="Comment answered, as its link or id; stops when later comments exist")
    sub.add_argument("--force", action="store_true", help="With --reply-to: post although later comments exist")
    tell = sub.add_mutually_exclusive_group()
    tell.add_argument("--notify", help="Session to tell, as for `ding send` (UUID, claude:<id>, agy:<id>, name, '#N', ticket URL); "
                                       "default for a type in [rule] notify_types: '#N'")
    tell.add_argument("--notify-role", metavar="NAME",
                      help="Standing role to check before posting and look up again on delivery")
    tell.add_argument("--no-notify", action="store_true",
                      help="Tell nobody, although the type notifies the ticket's executor by default")
    sub.add_argument("--edit-body", action="store_true", help="Replace the ticket body, not add a comment; needs --base")
    sub.add_argument("--base", help="With --edit-body: file holding the body you started from; stops if the ticket's "
                                    "body differs from it")
    where = sub.add_mutually_exclusive_group()
    where.add_argument("--ref", default="origin/main", help="check-refs: Git revision the references point into "
                                                            "(default: origin/main)")
    where.add_argument("--root", type=Path, help="check-refs: directory to read files from instead")
    sub.add_argument("--tolerance", type=int, default=0, help="check-refs: lines around a reference that may hold its name")
    sub.add_argument("--repo", help="Repository (default: repo in .dkitchen.toml, then the one gh sees)")
    sub.add_argument("--offline", action="store_true", help="check-refs: do not ask GitHub")
    sub = commands.add_parser("ticket", help="Open a ticket from a draft after `ding check-refs` finds nothing wrong "
                                              "in it")
    sub.add_argument("draft", help="Draft file (UTF-8): the ticket's body")
    sub.add_argument("--title", required=True, help="The ticket's title")
    sub.add_argument("--parent", type=int, help="Open it as a sub-ticket of this ticket: the body then starts with "
                                                "the [sessions] parent line, and it is attached as a sub-issue")
    where = sub.add_mutually_exclusive_group()
    where.add_argument("--ref", default="origin/main", help="check-refs: Git revision the references point into "
                                                            "(default: origin/main)")
    where.add_argument("--root", type=Path, help="check-refs: directory to read files from instead")
    sub.add_argument("--tolerance", type=int, default=0, help="check-refs: lines around a reference that may hold its name")
    sub.add_argument("--repo", help="Repository (default: repo in .dkitchen.toml, then the one gh sees)")
    sub.add_argument("--offline", action="store_true", help="check-refs: do not ask GitHub")
    sub.add_argument("--show-recent", action="store_true",
                     help="Print open issues created or updated in the last 24h on stderr before creating the ticket")
    sub = commands.add_parser("check", help="Run the repo checks: layout of added files, Ruff, import contracts, "
                                            "guard changes, and the repo's own checks",
                              description="Layout rules apply to the files added since --base; Ruff, import-linter "
                                          "and the [check] commands look at the whole tree. A change to the checks needs a "
                                          "`Guard-change: #<ticket> <reason>` commit trailer. Areas: library, tools, "
                                          "experiments, tests, docs, outputs, assets, vendor, set in [check] of "
                                          ".dkitchen.toml. Exit 0 passed, 1 problems, 2 could not run.")
    sub.add_argument("--base", default="origin/main", help="Revision to compare with (default: origin/main)")
    sub.add_argument("--json", action="store_true", help="Print the findings as JSON")
    sub = commands.add_parser("map", help="List each Python module with the first line of its docstring")
    sub.add_argument("paths", nargs="*", help="Folders to map (default: the library areas in [check])")
    sub = commands.add_parser("check-refs", help="Check `file:line`, sha256, ticket, PR, and comment references "
                                                 "in a draft comment")
    sub.add_argument("draft", nargs="+", help="Draft comment file; several files are checked one by one and "
                                              "the exit status is nonzero when any has a wrong reference")
    where = sub.add_mutually_exclusive_group()
    where.add_argument("--ref", default="origin/main", help="Git revision the references point into (default: origin/main)")
    where.add_argument("--root", type=Path, help="Directory to read files from instead, such as a worktree or output folder")
    sub.add_argument("--tolerance", type=int, default=0, help="Lines around a reference that may hold its name (default: 0)")
    sub.add_argument("--repo", help="Repository that bare #N numbers refer to (default: repo in .dkitchen.toml, "
                                    "then the one gh sees)")
    sub.add_argument("--offline", action="store_true", help="Do not ask GitHub; list ticket and link references as "
                                                            "not checked")
    argv = list(sys.argv[1:] if argv is None else argv)
    command = []
    if argv and argv[0] in {"run", "launch"} and "--" in argv:
        separator = argv.index("--")
        command = argv[separator + 1:]
        argv = argv[:separator]
    if argv and argv[0] == "send" and send_parser is not None:
        args = send_parser.parse_intermixed_args(argv[1:])
        args.action = "send"
    else:
        args = parser.parse_args(argv)
    if args.action == "send":
        positionals = [value for value in (args.target_or_message, args.positional_message) if value is not None]
        has_flag_target = args.issue is not None or args.role is not None
        if has_flag_target:
            if len(positionals) > 1:
                send_parser.error("too many positional arguments for send")
            args.thread_id = None
            if len(positionals) == 1:
                if args.message is not None or args.message_file is not None:
                    send_parser.error("positional message cannot be combined with --message or --message-file")
                args.message = positionals[0]
        else:
            if not positionals:
                send_parser.error("send requires a target (TARGET, --issue, or --role)")
            args.thread_id = positionals[0]
            if len(positionals) == 2:
                if args.message is not None or args.message_file is not None:
                    send_parser.error("positional message cannot be combined with --message or --message-file")
                args.message = positionals[1]
        if args.message is None and args.message_file is None:
            send_parser.error("send requires a message (positional MESSAGE, --message, or --message-file)")
    if args.action == "rename" and not args.name.strip():
        parser.error("--name must contain non-whitespace text")
    if getattr(args, "issue", None) is not None and args.issue <= 0:
        parser.error("--issue must be a positive issue number")
    if getattr(args, "parent", None) is not None and args.parent <= 0:
        parser.error("--parent must be a positive issue number")
    if getattr(args, "deps_open", None) is not None and not args.deps_open.strip():
        parser.error("--deps-open requires a nonempty reason")
    if args.action in {"own", "close", "release"} and args.ticket <= 0:
        parser.error("ticket must be a positive issue number")
    if args.action == "rule":
        if args.ticket <= 0:
            parser.error("ticket must be a positive issue number")
        if args.edit_body and (args.reply_to or args.force):
            parser.error("--edit-body edits the ticket body; --reply-to and --force belong to comments")
        if args.edit_body != (args.base is not None):
            parser.error("--edit-body and --base go together")
        if args.force and not args.reply_to:
            parser.error("--force goes with --reply-to")
    if args.action == "ticket" and not args.title.strip():
        parser.error("--title must contain non-whitespace text")
    if args.action in {"watch", "waits"} and args.role is not None and not args.role:
        parser.error("--for must contain non-whitespace text")
    if args.action == "waits" and args.minutes is not None and (not math.isfinite(args.minutes) or args.minutes < 0):
        parser.error("--minutes must be a nonnegative finite number")
    if args.action == "launch" and args.skip_preflight is not None and not args.skip_preflight.strip():
        parser.error("--skip-preflight requires a nonempty reason")
    if args.action == "launch" and args.no_progress is not None and (not args.no_progress.strip() or args.progress):
        parser.error("--no-progress requires a nonempty reason and excludes --progress")
    if args.action in {"run", "launch"} and not command:
        parser.error(f"{args.action} requires a task command after --")
    try:
        if args.action == "new":
            if args.name is not None and not args.name.strip():
                parser.error("--name must contain non-whitespace text")
            if args.parent is None and (args.title is not None or args.replace and args.issue is None):
                parser.error("--title goes with --parent, and --replace with --issue")
            from dkitchen import config
            where = Path(args.cwd).expanduser().resolve() if args.cwd else None
            if args.cwd is not None and (where is None or not where.is_dir()):
                raise ValueError("new validation: --cwd must name an existing directory.")
            settings = config.dispatch_config(where)
            resolve_dispatch(args, settings)
            args.agy_model = (args.model if args.model is not None else settings.executor.agy_model).strip()
            args.agy_project = (args.project if args.project is not None else settings.executor.agy_project).strip()
            args.agy_fallback = settings.executor.agy_fallback
            args.kitchen_root = settings.root if settings.split else None
            if settings.split:
                from dkitchen import kitchens
                if where is None:
                    parser.error(f"--cwd must name a worktree of the code repo {settings.code}")
                kitchens.code_checkout(settings, where)
                args.pointer = kitchens.executor_pointer(settings)
            if args.executor == "codex" and not args.print:
                for flag, value in (("--cwd", args.cwd), ("--name", args.name)):
                    if value is None:
                        parser.error(f"{flag} is required to create a Codex session (or pass --print)")
            if args.via == "native" and args.executor == "agy" and not args.print:
                from dkitchen import agy
                if not agy.available() and args.agy_fallback == "tmux":
                    if args.cwd is None:
                        parser.error("--cwd is required to launch an agy CLI session in tmux (or pass --print)")
                    if args.issue is None and args.parent is None:
                        # The tmux session has no address until it runs `ding claim`, which needs a ticket.
                        parser.error("--issue or --parent is required to launch an agy CLI session in tmux: it gets "
                                     "its address only from the owner line `ding claim` posts (or pass --print)")
            if args.issue is not None or args.parent is not None:
                return dispatch_ticket(args, settings, where, parser)
            if args.show_recent:
                try:
                    print_recent_open_issues(settings.repository())
                except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                    pass
            return new_task(args)
        if args.action == "rule":
            from dkitchen import config, rule
            return rule.rule(args, config.load())
        if args.action == "ticket":
            from dkitchen import config, ticket
            return ticket.ticket(args, config.load())
        if args.action in {"check", "map"}:
            from dkitchen import check, config
            return (check.check if args.action == "check" else check.module_map)(args, config.load())
        if args.action == "check-refs":
            from dkitchen import refs
            return refs.check_refs(args)
        if args.action in {"pr", "code-issue"}:
            from dkitchen import config, outbound
            if args.action == "pr" and (args.ready is None) == (args.title is None or args.body_file is None):
                parser.error("pr takes --title and --body-file to open a PR, or --ready N to mark one ready")
            return (outbound.pr if args.action == "pr" else outbound.code_issue)(args, config.load())
        if args.action == "kitchen":
            from dkitchen import config, kitchens
            if args.words and (args.words[0] != "link" or len(args.words) != 2):
                parser.error("kitchen takes no words, or link CODE_CHECKOUT")
            here = config.repository_root()
            settings = config.load()
            return kitchens.link(settings, args.words[1], here) if args.words else kitchens.show(settings, here)
        if args.action == "role":
            from dkitchen import config, roles
            return roles.role(args, config.load())
        if args.action == "night":
            from dkitchen import config, night
            return night.night(args, config.load())
        if args.action == "review":
            shape = ["verdict"] if len(args.words) == 1 and args.ticket is not None else ["pr", "sha", "verdict"]
            if len(args.words) != len(shape) or args.words[-1] not in {"pass", "changes"}:
                parser.error("review takes PR SHA pass|changes (with --ticket N in a shared code repo, or in a kitchen kept in its own repo), "
                             "or --ticket N pass|changes")
            values = dict(zip(shape, args.words))
            if "pr" in values and not values["pr"].isdigit():
                parser.error(f"review: PR must be a number, not {values['pr']!r}")
            args.pr = int(values["pr"]) if "pr" in values else None
            args.sha, args.verdict = values.get("sha"), values["verdict"]
            if args.pr is None:
                from dkitchen import config, verdict
                return verdict.review_ticket(args, config.load())
        if args.action == "ready":
            from dkitchen import config, roles
            return roles.ready(config.load(), args.role, args.generation)
        if args.action in {"relay", "merge", "review", "log", "watch", "waits"}:
            from dkitchen import config, orchestrate, watch
            if args.action == "watch" and len(argv) == 1 and orca.in_orca():
                return watch.home_watch(args)
            settings = config.load()
            if args.action == "watch" and args.via == "orca-bot":
                return watch.bot_watch(args, settings, argv[1:])
            if args.action == "watch" and (args.stop or args.bot_worker is not None
                                           or args.until_ready or args.generation is not None):
                raise ValueError("Use --via orca-bot for Bot watches")
            if args.action == "watch" and orca.in_orca():
                raise ValueError("Use ding inbox --role NAME --claim in an Orca Bot Home Chat")
            if args.action == "watch" and not args.watch_worker:
                if args.background:
                    return background_watch(args, settings, argv[1:])
                if args.socket:
                    raise ValueError("watch --socket requires --background")
            handler = getattr(watch, args.action) if args.action in {"watch", "waits"} else getattr(orchestrate, args.action)
            return handler(args, settings)
        if args.action == "delivery":
            client_id = str(args.message_id)
            record = args.record or run_registry().with_name("sent.jsonl")
            result = check_delivery(client_id, record, args.socket)
            print(json.dumps({"client_message_id": client_id, **result}))
            return 0
        if args.action == "board":
            fields = args.status_fields
            if args.status and fields is None:
                environment = os.environ.get("DING_STATUS_FIELDS")
                try:
                    fields = status_fields(environment) if environment is not None else None
                except argparse.ArgumentTypeError as exc:
                    parser.error(f"DING_STATUS_FIELDS {exc}")
                if fields is None:
                    from dkitchen import config
                    fields = config.load().status.fields
            findings = unwrapped_tasks(min_age=args.min_age, min_cpu=args.min_cpu)
            try:
                board_kwargs = {"include_head": False} if args.no_head else {}
                show_board(args.socket, all_threads=args.all, status=fields if args.status else None,
                           no_issue_lookup=args.no_issue_lookup, **board_kwargs)
            finally:
                show_unwrapped(findings)
            return 0
        if args.action == "launch":
            return launch_task(args, command)
        if args.action == "recover":
            return recover_executor(github_repository(), args.ticket, args.dispatch)
        if args.action == "release":
            return release_executor(github_repository(), args.ticket, failed=args.failed,
                                    lost_jobs=tuple(args.lost_job), ack_jobs=tuple(args.ack_job), reason=args.reason)
        if args.action == "claim":
            return claim_task(args)
        if args.action in {"own", "close"}:
            from dkitchen import config, copies
            settings = config.load()
            if args.action == "close":
                repo = settings.kitchen_repo()
                with dispatch_lock(repo, args.ticket):
                    guard_dispatch(repo, args.ticket)
                    return copies.close(args, settings)
            return copies.own(args, settings)
        if args.action == "inbox":
            if args.generation is not None and not args.claim:
                raise ValueError("--generation requires --claim")
            if args.receipt is not None and args.ack is None:
                raise ValueError("--receipt requires --ack")
            has_batch = any(value is not None for value in (args.ack, args.resume, args.review))
            home = (orca.in_orca() and args.session is None and args.role is None
                    and not (args.claim or args.wait or args.all))
            if home or args.claim or has_batch or args.role is not None:
                from dkitchen import config, roles
                if home:
                    result = roles.home_inbox(args.ack, args.resume, review=args.review, receipt=args.receipt)
                else:
                    if args.session is not None or not (has_batch or args.claim and args.role):
                        raise ValueError("use ding inbox --role NAME --claim, --resume BATCH, --review BATCH or --ack BATCH")
                    result = roles.bot_inbox(config.load(), args.role, args.ack, args.resume, generation=args.generation,
                                             review=args.review, receipt=args.receipt)
                print(json.dumps(result, ensure_ascii=False))
                return 0
            session = args.session
            kind = None
            if session is None:
                caller = inbox.current_session()
                if caller is None or caller[0] not in inbox.PREFIXES:
                    raise ValueError("inbox needs a session id outside a Claude Code or Antigravity (agy) session")
                kind, session = caller
            return inbox.wait(session, block=args.wait, show_all=args.all, kind=kind)
        if args.action == "send" and args.sender is None:
            from dkitchen import config, roles
            if calling_executor():
                args.sender = None
            elif orca.in_orca():
                args.bot_sender = roles.bot_sender(config.load())
                args.sender = args.bot_sender.role
            else:
                try:
                    args.sender = roles.current_role(config.load())
                except (OSError, ValueError, RuntimeError):
                    pass
        if args.action in {"send", "run"}:
            args.message = message_text(args.message, args.message_file, args.sender)
        if args.action == "send":
            if args.supersede and args.sender is None:
                parser.error("--supersede needs --from, to tell whose queued messages to delete")
            return send_task(args)
        role_name = getattr(args, "role", None)
        if role_name is not None:
            from dkitchen import config, roles
            args.bound_role = roles.assignment(role_name, config.load())
            args.thread_id = args.bound_role.thread_id
            if args.bound_role.binding and args.action != "run":
                if args.action not in {"status", "info"}:
                    raise ValueError(f"{args.action} is unavailable for an Orca Bot role")
                print(json.dumps(roles.bot_status(args.bound_role.binding, **args.bound_role.route)))
                return 0
        else:
            target, issue = args.thread_id, args.issue
            if args.action == "run":
                target, issue = normalize_target(target, issue), None
            args.thread_id = resolve_target(target, issue, args.socket)
            if is_orca_executor(args.thread_id):
                if args.action != "run":
                    return show_executor(args, normalize_target(target, issue))
                args.orca_binding = executor_route(args.thread_id, target)
                args.thread_id = args.orca_binding["thread_id"]
            elif args.action == "run" and re.fullmatch(rf"{ISSUE_REPOSITORY}#[1-9][0-9]*", target or ""):
                args.native_ticket = target
        if args.action == "run":
            return run_task(args, command)
        if inbox.is_target(args.thread_id):
            return show_claude(args)
        path = socket_for_thread(args.thread_id, args.socket)
        if args.action == "rename":
            with app_server(path) as call:
                call("thread/name/set", {"threadId": args.thread_id, "name": args.name})
            print(args.thread_id)
            return 0
        if args.action == "info":
            with app_server(path) as call:
                print(json.dumps(read_info(call, args.thread_id), ensure_ascii=False))
            return 0
        result = query(args.thread_id, path, status_only=args.action == "status")
        if args.action == "read" and args.head:
            result = reply_head(result)
        print(json.dumps(result, ensure_ascii=False) if args.action == "status" else result)
        return 0
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"ding: {exc}", file=sys.stderr)
        return 2 if args.action == "ready" else 1


if __name__ == "__main__":
    raise SystemExit(main())
