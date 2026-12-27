"""Identity and local delivery for Orca Bot roles and read-only checks for executor chats."""
from __future__ import annotations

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
_SESSION_ID = "ORCA_AGENT_SESSION_ID"
_CLI_TIMEOUT = 5
_EXECUTOR_TIMEOUT = 3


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


def _metadata(*command: str, runtime_id: str | None = None, timeout: float = _CLI_TIMEOUT) -> tuple[dict, str]:
    try:
        process = subprocess.run(
            ["orca", *command, "--environment", "local", "--json"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=timeout, check=True,
        )
    except (OSError, subprocess.SubprocessError):
        raise ValueError("Local Orca CLI is unavailable") from None
    try:
        response = json.loads(process.stdout)
    except ValueError:
        raise ValueError("Orca CLI returned incompatible metadata") from None
    if not isinstance(response, dict) or response.get("ok") is not True:
        raise ValueError("Local Orca could not verify Bot metadata")
    result = response.get("result")
    meta = response.get("_meta")
    reported_id = meta.get("runtimeId") if isinstance(meta, dict) else None
    if not isinstance(result, dict) or not isinstance(reported_id, str) or not reported_id:
        raise ValueError("Orca CLI returned incompatible metadata")
    if runtime_id is not None and reported_id != runtime_id:
        raise ValueError("Orca runtime changed during Bot verification")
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


def _executor_directory() -> Path:
    from dkitchen.config import state_root

    return state_root() / "orca" / "executors"


def executor_path(thread_id: str) -> Path:
    if not isinstance(thread_id, str) or str(UUID(thread_id)) != thread_id:
        raise ValueError("Expected a canonical Codex thread ID")
    return _executor_directory() / f"{thread_id}.json"


def _unique_fields(pairs: list[tuple]) -> dict:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate Orca binding field")
    return fields


def _executor_record(path: Path) -> dict | None:
    from dkitchen.ding import ISSUE_REPOSITORY

    try:
        if path != executor_path(path.stem) or path.is_symlink() or not path.is_file():
            return None
        record = json.loads(path.read_bytes(), object_pairs_hook=_unique_fields)
    except (OSError, ValueError, RecursionError):
        return None
    if (isinstance(record, dict) and record.get("thread_id") == path.stem
            and isinstance(record.get("repo"), str) and re.fullmatch(ISSUE_REPOSITORY, record["repo"])
            and type(record.get("ticket")) is int and record["ticket"] > 0):
        return record
    return None


def executor_paths() -> list[Path]:
    return sorted(_executor_directory().glob("*.json"))


def _executor_records() -> Iterator[dict]:
    for path in executor_paths():
        if record := _executor_record(path):
            yield record


def protects_copy(path: Path) -> bool:
    """An older ticket may still have the same worktree or its parent in the copy registry."""
    target = path.resolve()
    for binding in executor_paths():
        row = _executor_record(binding)
        worktree = row.get("worktree_id") if row else None
        cwd = worktree.partition("::")[2] if isinstance(worktree, str) else ""
        if not cwd.startswith("/") or "\0" in cwd:
            return True
        root = Path(cwd).resolve()
        if root.is_relative_to(target) or target.is_relative_to(root):
            return True
    return False


def executor_keys() -> Iterator[tuple[str, int, str]]:
    for row in _executor_records():
        yield row["repo"], row["ticket"], row["thread_id"]


def executor_status(repo: str, number: int, thread_id: str, *, deadline: float | None = None) -> ExecutorStatus:
    """Only the pinned local chat can establish that a released executor has finished."""
    def unknown(reason: str) -> ExecutorStatus:
        return ExecutorStatus(thread_id, "unknown", "Orca executor", "", None, f"Orca executor unknown: {reason}")

    end = time.monotonic() + _EXECUTOR_TIMEOUT
    if deadline is not None:
        end = min(end, deadline)
    try:
        path = executor_path(thread_id)
    except ValueError:
        return unknown("invalid Codex thread ID")
    row = _executor_record(path)
    if not row or (row["repo"], row["ticket"]) != (repo, number):
        return unknown("missing or mismatched local binding")
    if (set(row) != {"repo", "ticket", "thread_id", "host", "runtime_id", "session_id", "worktree_id",
                     "released", "pending"}
            or not all(isinstance(row[k], str) and row[k].strip()
                       for k in ("host", "runtime_id", "session_id", "worktree_id"))
            or not isinstance(row["released"], bool) or not isinstance(row["pending"], bool)):
        return unknown("invalid local binding")
    session = row["session_id"]
    workspace, _, cwd = row["worktree_id"].partition("::")
    if (not workspace or not cwd.startswith("/") or "\0" in cwd
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", session)):
        return unknown("invalid worktree or chat ID")
    try:
        if row["host"] != local_host():
            return unknown("binding belongs to another host")
        if any((other.get("host"), other.get("runtime_id"), other.get("session_id"))
               == (row["host"], row["runtime_id"], session)
               for other in _executor_records() if other["thread_id"] != thread_id):
            return unknown("conflicting chat bindings")
        remaining = end - time.monotonic()
        if remaining <= 0:
            return unknown("status deadline exceeded")
        result, _ = _metadata("agent", "show", session, runtime_id=row["runtime_id"], timeout=remaining)
        places = _rows(result, "places")
    except (OSError, ValueError, RecursionError):
        return unknown("local chat unavailable or runtime changed")
    if _executor_record(path) != row:
        return unknown("binding changed during status check")
    if result.get("kind") != "chat" or result.get("orcaSessionId") != session or len(places) != 1:
        return unknown("chat missing, changed or ambiguous")
    place = places[0]
    if ("server" in place or place.get("kind") != "chat" or place.get("agent") != "codex" or place.get("hostId") != "local"
            or place.get("orcaSessionId") != session or place.get("worktreeId") != row["worktree_id"]):
        return unknown("chat identity changed")
    state = place.get("state")
    if state not in ("working", "done") or state == "done" and place.get("mainAgentState", state) != state:
        return unknown("unverified chat state")
    name, reply = place.get("title"), place.get("lastAssistantMessage")
    blocker = None
    if row["pending"]:
        blocker = "Orca dispatch pending reconciliation"
    elif state == "working":
        blocker = "Orca executor still working"
    elif not row["released"]:
        blocker = "Orca executor not released"
    return ExecutorStatus(thread_id, state, name if isinstance(name, str) and name else "Orca executor",
                          cwd, reply if isinstance(reply, str) else None, blocker)


def _binding(bot: str | None, *, caller: bool) -> Binding:
    if caller and not os.environ.get(_SESSION_ID, "").strip():
        raise ValueError("Run this from the Orca Bot's owner Home Chat")
    status, runtime_id = _metadata("status")
    target, runtime = status.get("target"), status.get("runtime")
    if (not isinstance(target, dict) or target.get("kind") != "local"
            or not isinstance(runtime, dict) or runtime.get("reachable") is not True
            or runtime.get("runtimeId") != runtime_id):
        raise ValueError("Local Orca runtime is unavailable")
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
