"""Identity and local delivery for Orca Bot roles."""
from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import time
from collections.abc import Mapping
from contextlib import closing, contextmanager
from dataclasses import dataclass
from uuid import uuid4

PREFIX = "orca-bot:"
_SESSION_ID = "ORCA_AGENT_SESSION_ID"
_CLI_TIMEOUT = 5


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


def _metadata(*command: str, runtime_id: str | None = None) -> tuple[dict, str]:
    try:
        process = subprocess.run(
            ["orca", *command, "--environment", "local", "--json"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=_CLI_TIMEOUT, check=True,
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
