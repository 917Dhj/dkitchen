"""File inboxes for Claude Code and Antigravity (agy) sessions.

`ding` cannot push a message into a Claude Code or Antigravity session, so the session pulls: it keeps
`ding inbox --wait` running as a background task, and the host wakes the session when that task exits. Senders append
to the session's inbox file; the waiter prints unread messages, marks them read, and exits.

Each session has, under ``$XDG_STATE_HOME/ding/inbox`` (default ``~/.local/state/ding/inbox``):

- ``<id>.jsonl``: append-only events: ``message``, ``read`` (ids the waiter printed), ``withdrawn`` (ids a sender
  superseded before they were read).
- ``<id>.lock``: held with ``flock`` by the live waiter, so liveness needs no pid check.
- ``<id>.waiter.json``: what the session recorded: its kind (``claude`` or ``agy``), the ticket it claimed and when,
  and its latest waiter's pid, transcript id (Claude) or app_data_dir (agy), working directory, start, last heartbeat,
  and stop.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from uuid import UUID, uuid4

PREFIX = "claude:"
AGY_PREFIX = "agy:"
PREFIXES = {"claude": PREFIX, "agy": AGY_PREFIX}
LABELS = {"claude": "Claude Code", "agy": "Antigravity"}
ACTIVE_MINUTES = 30  # a Claude owner without a waiter still counts as working this long after its last read
HEARTBEAT_SECONDS = 60  # how often a live waiter stamps its record, so a killed waiter's last moment is known
STAMPS = ("claimed_ns", "started_ns", "seen_ns", "stopped_ns")  # moments the session had, or took, a waiter
SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")


def state_root() -> Path:
    from dkitchen.config import state_root as ding_state_root
    return ding_state_root() / "inbox"


def valid_id(value: str) -> bool:
    return bool(SESSION_ID.fullmatch(value))


PROC = Path("/proc")


def _process_kind(argv: list[str]) -> str | None:
    """Which agent host a process command line belongs to, or None."""
    if not argv:
        return None
    names = [Path(part).name for part in argv[:4] if part and not part.startswith("-")]
    if any(name in {"codex", "codex.js", "codex.py"} or re.fullmatch(r"codex-[A-Za-z0-9_-]+", name) for name in names):
        return "codex"
    if any(name in {"agy", "antigravity"} for name in names) or (
        names and names[0] == "language_server" and any("antigravity" in part.lower() for part in argv)
    ):
        return "agy"
    if any(name in {"claude", "claude.js"} for name in names) or any(
        "claude-code" in part or "ccd-cli" in part for part in argv[:4]
    ):
        return "claude"
    return None


_SHELLS = frozenset({"sh", "bash", "zsh", "dash", "fish", "ksh", "csh", "tcsh"})


def _ancestor_kind_ps(candidates: set[str], pid: int) -> str | None:
    """macOS/BSD fallback when `/proc` is absent: walk parent processes via `ps`."""
    current = pid
    seen: set[int] = set()
    while current > 1 and current not in seen:
        seen.add(current)
        try:
            result = subprocess.run(
                ["ps", "-ww", "-o", "ppid=,args=", "-p", str(current)],
                capture_output=True,
                text=True,
                errors="replace",
                timeout=2,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            break
        line = result.stdout.strip()
        if result.returncode != 0 or not line:
            break
        parts = line.split(None, 1)
        if not parts[0].isdigit():
            break
        argv = parts[1].split() if len(parts) > 1 else []
        is_shell_cmd = (
            bool(argv)
            and Path(argv[0]).name.lstrip("-") in _SHELLS
            and any(tok.startswith("-") and not tok.startswith("--") and "c" in tok for tok in argv[1:4])
        )
        kind = None if is_shell_cmd else _process_kind(argv)
        if kind in candidates:
            return kind
        current = int(parts[0])
    return None


def _ancestor_kind(candidates: set[str], *, pid: int | None = None, proc: Path | None = None) -> str | None:
    """Nearest ancestor process matching one of `candidates`, to break ties when a shell inherits stale env vars."""
    proc = PROC if proc is None else proc
    current = os.getpid() if pid is None else pid
    if not proc.is_dir():
        return _ancestor_kind_ps(candidates, current) if proc == Path("/proc") else None
    seen: set[int] = set()
    while current > 1 and current not in seen:
        seen.add(current)
        try:
            stat = (proc / str(current) / "stat").read_text(encoding="utf-8", errors="replace")
            raw = (proc / str(current) / "cmdline").read_bytes()
        except OSError:
            break
        argv = [part.decode("utf-8", errors="replace") for part in raw.split(b"\0") if part]
        kind = _process_kind(argv)
        if kind in candidates:
            return kind
        fields = stat.rsplit(")", 1)[-1].split()
        if len(fields) < 2 or not fields[1].isdigit():
            break
        current = int(fields[1])
    return None


def provider_sessions(environ) -> dict[str, str]:
    """Provider IDs may sign a verified Worker's comment without changing its routing."""
    found: dict[str, str] = {}
    try:
        found["codex"] = str(UUID(environ.get("CODEX_THREAD_ID", "")))
    except ValueError:
        pass
    for key in ("CLAUDE_CODE_HOST_SESSION_ID", "CLAUDE_CODE_SESSION_ID"):
        value = environ.get(key, "").strip()
        if value and valid_id(value):
            found["claude"] = value
            break
    try:
        found["agy"] = str(UUID(environ.get("ANTIGRAVITY_CONVERSATION_ID", "")))
    except ValueError:
        pass
    return found


def current_session(environ: dict | None = None) -> tuple[str, str] | None:
    """The calling session as (kind, id): ("codex", thread id), ("claude", session id), or ("agy", conversation id)."""
    from_os = environ is None
    environ = os.environ if from_os else environ
    from dkitchen import orca
    if orca.in_orca(environ):
        return None
    found = provider_sessions(environ)
    if not found:
        return None
    if len(found) > 1 and from_os:
        nearest = _ancestor_kind(set(found))
        if nearest is not None:
            return nearest, found[nearest]
    for kind in ("codex", "claude", "agy"):
        if kind in found:
            return kind, found[kind]
    return None


def kind_of(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    for kind, prefix in PREFIXES.items():
        if value.startswith(prefix):
            return kind
    return None


def is_target(value: object) -> bool:
    return kind_of(value) is not None


def label(kind: str | None) -> str:
    return LABELS.get(kind or "claude", "Claude Code")


def target(session_id: str, kind: str | None = None) -> str:
    inferred = kind_of(session_id)
    if inferred is not None:
        session_id = bare(session_id)
        kind = kind or inferred
    kind = kind or "claude"
    if kind not in PREFIXES:
        raise ValueError(f"unsupported inbox session kind: {kind!r}")
    if not valid_id(session_id):
        raise ValueError(f"not a {label(kind)} session id: {session_id!r}")
    return PREFIXES[kind] + session_id


def bare(value: str) -> str:
    kind = kind_of(value)
    return value[len(PREFIXES[kind]):] if kind is not None else value


def session_kind(session_id: str, root: Path | None = None, *, default: str = "claude") -> str:
    kind = kind_of(session_id)
    if kind is not None:
        return kind
    stored = recorded(session_id, root).get("kind")
    return stored if stored in PREFIXES else default


def paths(session_id: str, root: Path | None = None) -> tuple[Path, Path, Path]:
    root = root or state_root()
    kind = kind_of(session_id)
    session_id = bare(session_id)
    if not valid_id(session_id):
        raise ValueError(f"not a {label(kind)} session id: {session_id!r}")
    return root / f"{session_id}.jsonl", root / f"{session_id}.lock", root / f"{session_id}.waiter.json"


def _ensure(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True, mode=0o700)


@contextmanager
def _locked(path: Path) -> Iterator[None]:
    """Serialize readers and writers of one inbox file."""
    _ensure(path.parent)
    with os.fdopen(os.open(f"{path}.mutex", os.O_CREAT | os.O_RDWR, 0o600), "r+") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        yield


def _append(path: Path, event: dict) -> None:
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    path.chmod(0o600)


def events(path: Path) -> list[dict]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []
    found = []
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            found.append(event)
    return found


def unread(path: Path) -> list[dict]:
    """Messages neither read nor withdrawn, oldest first."""
    found = events(path)
    closed = {item for event in found if event.get("event") in {"read", "withdrawn"}
              for item in event.get("ids", [])}
    return [event for event in found if event.get("event") == "message" and event.get("id") not in closed]


def listener(session_id: str, root: Path | None = None) -> dict | None:
    """What the live waiter recorded, or None when no waiter holds the lock."""
    _, lock, info = paths(session_id, root)
    if not lock.exists():
        return None
    with os.fdopen(os.open(lock, os.O_RDWR), "r+") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            try:
                recorded = json.loads(info.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                recorded = {}
            return recorded if isinstance(recorded, dict) else {}
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    return None


def deliver(session_id: str, text: str, sender: str | None, *, message_id: str | None = None,
            supersede: bool = False, root: Path | None = None, route: dict | None = None) -> dict:
    """Append a message; report whether a waiter is there to read it."""
    inbox, _, _ = paths(session_id, root)
    message_id = message_id or str(uuid4())
    destination = route or {"role": None}
    result = {"outcome": "failed", "error": None, "inbox": str(inbox), "message_id": message_id, "withdrawn": []}
    with _locked(inbox):
        if supersede:
            earlier = [event["id"] for event in unread(inbox)
                       if sender is not None and event.get("sender") == sender
                       and all(event.get(k) == v for k, v in destination.items())]
            if earlier:
                _append(inbox, {"event": "withdrawn", "ids": earlier, "by": sender, "time_ns": time.time_ns()})
                result["withdrawn"] = earlier
        _append(inbox, {"event": "message", "id": message_id, "sender": sender, "text": text,
                        "time_ns": time.time_ns(), **destination})
    alive = listener(session_id, root)
    if alive is None:
        result.update(outcome="no_listener",
                      error="no `ding inbox --wait` is running for this session; the message waits in its inbox")
    else:
        result.update(outcome="inbox_queued", listener_pid=alive.get("pid"))
    return result


def for_role(message: dict, repo: str, role: str, *, legacy: bool) -> bool:
    if "role" not in message:
        return legacy
    return message["role"] == role and message.get("repo") == repo


def reader_lock(session_id: str, root: Path | None = None):
    path, _, _ = paths(session_id, root)
    return _locked(path.with_suffix(".reader"))


def mark_read(session_id: str, messages: list[dict], root: Path | None = None) -> None:
    if messages:
        path, _, _ = paths(session_id, root)
        with _locked(path):
            _append(path, {"event": "read", "ids": [item["id"] for item in messages], "time_ns": time.time_ns()})


def take(session_id: str, root: Path | None = None) -> list[dict]:
    with reader_lock(session_id, root):
        messages = pending(session_id, root)
        mark_read(session_id, messages, root)
        return messages


def pending(session_id: str, root: Path | None = None) -> list[dict]:
    inbox, _, _ = paths(session_id, root)
    with _locked(inbox):
        return unread(inbox)


def show(session_id: str, messages: list[dict], out, root: Path | None = None, *, heading: bool = False) -> bool:
    """Flush before marking read, so a failed write leaves the messages for the next reader."""
    ids = {message["id"] for message in messages}
    with reader_lock(session_id, root):
        current = [item for item in pending(session_id, root) if item["id"] in ids]
        if not current:
            return False
        if heading:
            print(f"{len(current)} message(s) in this session's inbox (ding send):", file=out)
        print(render(current), file=out, flush=True)
        mark_read(session_id, current, root)
        return True


def active(session_id: str, root: Path | None = None, minutes: float = ACTIVE_MINUTES) -> bool:
    """A waiter runs now, or the session claimed, had a waiter, or read messages within the last `minutes`."""
    if listener(session_id, root) is not None:
        return True
    return time.time_ns() - session(session_id, root)["last_activity_ns"] < minutes * 60e9


def recorded(session_id: str, root: Path | None = None) -> dict:
    """What claims and waiters recorded for the session, or {}."""
    _, _, info = paths(session_id, root)
    try:
        value = json.loads(info.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _record(session_id: str, root: Path | None = None, **fields) -> None:
    """Merge fields into the session's record; claims and the waiter's heartbeat must not overwrite each other."""
    _, _, info = paths(session_id, root)
    with _locked(info):
        value = {**recorded(session_id, root), **fields}
        temporary = info.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(value, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(temporary, info)


def known(session_id: str, root: Path | None = None) -> bool:
    """Whether ding has an inbox or a record for this session."""
    inbox, _, info = paths(session_id, root)
    return inbox.exists() or info.exists()


def note_claim(session_id: str, root: Path | None = None, *, ticket: str | None = None,
               cwd: str | None = None, kind: str | None = None, title: str | None = None) -> None:
    """Record a claim (or newly created session), so it counts as working before its first waiter starts."""
    fields = {key: value for key, value in (("ticket", ticket), ("cwd", cwd), ("kind", kind), ("title", title)) if value}
    if kind == "agy":
        app_data_dir = os.environ.get("ANTIGRAVITY_APP_DATA_DIR")
        if app_data_dir:
            fields["app_data_dir"] = app_data_dir
    _record(session_id, root, claimed_ns=time.time_ns(), **fields)


def session(session_id: str, root: Path | None = None) -> dict:
    """The session's record plus its id, whether a waiter listens, its last read, and its last activity."""
    value = recorded(session_id, root)
    read = last_read(session_id, root)
    activity = max([read or 0, *(value.get(key) or 0 for key in STAMPS)])
    return {**value, "id": session_id, "listening": listener(session_id, root) is not None,
            "last_read_ns": read, "last_activity_ns": activity}


def sessions(root: Path | None = None, *, cwds: set[str] | None = None, since: float | None = None) -> list[dict]:
    """Every session with a record, newest activity first.

    When `cwds` is given, keep only sessions whose recorded cwd lies under one of those paths.
    When `since` (Unix seconds) is given, skip sessions without a live waiter whose waiter stamps and inbox mtime
    are older than `since`.
    """
    root = root or state_root()
    resolved_roots = [Path(cwd).resolve() for cwd in cwds] if cwds is not None else None
    since_ns = since * 1e9 if since is not None else None
    found = []
    for path in root.glob("*.waiter.json"):
        session_id = path.name.removesuffix(".waiter.json")
        if not valid_id(session_id):
            continue
        if resolved_roots is not None or since_ns is not None:
            value = recorded(session_id, root)
            if resolved_roots is not None:
                cwd = value.get("cwd")
                if not isinstance(cwd, str) or not os.path.isabs(cwd):
                    continue
                if not any(Path(cwd).resolve().is_relative_to(r) for r in resolved_roots):
                    continue
            listening: bool | None = None
            if since_ns is not None:
                max_stamp = max((value.get(key) or 0 for key in STAMPS), default=0)
                if max_stamp < since_ns:
                    listening = listener(session_id, root) is not None
                    if not listening:
                        inbox_path, _, _ = paths(session_id, root)
                        try:
                            inbox_mtime_ns = inbox_path.stat().st_mtime_ns
                        except OSError:
                            inbox_mtime_ns = 0
                        if inbox_mtime_ns < since_ns - 1_000_000_000:
                            continue
            read = last_read(session_id, root)
            activity = max([read or 0, *(value.get(key) or 0 for key in STAMPS)])
            if listening is None:
                listening = listener(session_id, root) is not None
            found.append({**value, "id": session_id, "listening": listening,
                          "last_read_ns": read, "last_activity_ns": activity})
        else:
            found.append(session(session_id, root))
    return sorted(found, key=lambda item: item["last_activity_ns"], reverse=True)


def silent_minutes(entry: dict, now_ns: int | None = None) -> float | None:
    """Minutes since the session last had a waiter (or claimed), or None while a waiter runs or nothing is known."""
    if entry.get("listening"):
        return None
    since = max(entry.get(key) or 0 for key in STAMPS)
    return ((now_ns or time.time_ns()) - since) / 60e9 if since else None


def _iso(stamp_ns: int | None) -> str | None:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(stamp_ns / 1e9)) if stamp_ns else None


def status(entry: dict, now_ns: int | None = None) -> dict:
    """What `ding status` prints for a Claude Code session."""
    value = {"type": "waiting" if entry.get("listening") else "no-waiter"}
    if entry.get("listening"):
        value["waiter_pid"] = entry.get("pid")
    minutes = silent_minutes(entry, now_ns)
    if minutes is not None:
        value["minutes_without_waiter"] = round(minutes, 1)
    value["last_read"] = _iso(entry.get("last_read_ns"))
    return value


def describe(entry: dict, now_ns: int | None = None) -> dict:
    """What `ding info` prints for an inbox session; `name` is None, since ding cannot see the title."""
    kind = entry.get("kind") if entry.get("kind") in PREFIXES else "claude"
    return {"id": target(entry["id"], kind), "name": None, "cwd": entry.get("cwd"), "status": status(entry, now_ns),
            "ticket": entry.get("ticket"), "transcript_id": entry.get("transcript_id")}


def transcript(transcript_id: str, home: Path | None = None) -> Path | None:
    """The Claude Code transcript file for this id, wherever its project folder is."""
    if not transcript_id or not valid_id(transcript_id):
        return None
    base = home or Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    found = sorted((base / "projects").glob(f"*/{transcript_id}.jsonl"), key=lambda path: path.stat().st_mtime)
    return found[-1] if found else None


def agy_transcript(session_id: str, app_data_dir: str | Path | None = None) -> Path | None:
    """The Antigravity (agy) transcript file for this conversation id, checking recorded and default app data dirs."""
    session_id = bare(session_id)
    if not session_id or not valid_id(session_id):
        return None
    roots: list[Path] = []
    if app_data_dir:
        roots.append(Path(app_data_dir))
    else:
        env_dir = os.environ.get("ANTIGRAVITY_APP_DATA_DIR")
        if env_dir:
            roots.append(Path(env_dir))
        roots.extend([Path.home() / ".gemini/antigravity-cli", Path.home() / ".gemini/antigravity"])
    seen: set[Path] = set()
    for base in roots:
        if base in seen:
            continue
        seen.add(base)
        path = base / "brain" / session_id / ".system_generated/logs/transcript.jsonl"
        if path.is_file():
            return path
    return None


def _lines_backwards(path: Path, chunk: int = 1 << 16) -> Iterator[bytes]:
    """The file's lines, last first, read from the end in chunks: transcripts grow to many megabytes."""
    with path.open("rb") as handle:
        position = handle.seek(0, os.SEEK_END)
        rest = b""
        while position > 0:
            step = min(chunk, position)
            position -= step
            handle.seek(position)
            lines = (handle.read(step) + rest).split(b"\n")
            rest = lines.pop(0)
            yield from reversed(lines)
        yield rest


def last_reply(transcript_id: str, home: Path | None = None) -> str | None:
    """The text of the transcript's last assistant message that has text, leaving out subagent (sidechain) turns."""
    path = transcript(transcript_id, home)
    if path is None:
        return None
    for line in _lines_backwards(path):
        if b'"assistant"' not in line:
            continue
        try:
            event = json.loads(line.decode("utf-8", errors="replace"))
        except ValueError:
            continue
        message = event.get("message") if isinstance(event, dict) else None
        if event.get("type") != "assistant" or event.get("isSidechain") or not isinstance(message, dict):
            continue
        content = message.get("content")
        texts = ([content] if isinstance(content, str) else
                 [item.get("text", "") for item in content or [] if isinstance(item, dict) and item.get("type") == "text"])
        text = "\n".join(part for part in texts if part.strip())
        if text.strip():
            return text
    return None


def agy_last_reply(session_id: str, app_data_dir: str | Path | None = None) -> str | None:
    """The text of an Antigravity (agy) transcript's last PLANNER_RESPONSE that has content.

    Best effort: the transcript under `brain/<id>/.system_generated/logs/` is Antigravity's internal log, not a
    published interface. When its place or format changes, this returns None and `ding read` says it found no reply;
    nothing else in ding depends on it."""
    path = agy_transcript(session_id, app_data_dir)
    if path is None:
        return None
    for line in _lines_backwards(path):
        if b'"PLANNER_RESPONSE"' not in line:
            continue
        try:
            event = json.loads(line.decode("utf-8", errors="replace"))
        except ValueError:
            continue
        if not isinstance(event, dict) or event.get("type") != "PLANNER_RESPONSE":
            continue
        content = event.get("content")
        if isinstance(content, str) and content.strip():
            return content.strip()
    return None


def entry_last_reply(entry: dict) -> str | None:
    """The last assistant reply for an inbox session record, dispatching on its kind."""
    kind = entry.get("kind") if entry.get("kind") in PREFIXES else "claude"
    if kind == "agy":
        return agy_last_reply(entry["id"], entry.get("app_data_dir"))
    return last_reply(entry.get("transcript_id") or "")


def by_transcript(transcript_id: str, root: Path | None = None) -> str | None:
    """The session whose waiter recorded this transcript id, newest first."""
    root = root or state_root()
    found = []
    for info in root.glob("*.waiter.json"):
        try:
            text = info.read_text(encoding="utf-8")
            if transcript_id not in text:
                continue
            recorded = json.loads(text)
        except (OSError, ValueError):
            continue
        if isinstance(recorded, dict) and recorded.get("transcript_id") == transcript_id:
            found.append((recorded.get("started_ns") or 0, info.name.removesuffix(".waiter.json")))
    return max(found)[1] if found else None


def last_read(session_id: str, root: Path | None = None) -> int | None:
    inbox, _, _ = paths(session_id, root)
    try:
        for line in _lines_backwards(inbox):
            if b'"read"' not in line:
                continue
            try:
                event = json.loads(line.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                continue
            if isinstance(event, dict) and event.get("event") == "read":
                return event.get("time_ns")
    except FileNotFoundError:
        return None
    return None


def render(messages: list[dict]) -> str:
    blocks = []
    for event in messages:
        sender = event.get("sender")
        when = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(event.get("time_ns", 0) / 1e9))
        head = f"--- message {event.get('id')} at {when}" + (f" from {sender}" if sender else "")
        blocks.append(f"{head}\n{event.get('text', '')}".rstrip())
    return "\n\n".join(blocks)


def _waiter_kind(session_id: str, kind: str | None, root: Path | None, environ: dict) -> str:
    """The kind a waiter records for this session: given, prefixed, recorded, or the caller's when it is the caller."""
    resolved = kind or kind_of(session_id)
    if resolved is not None:
        return resolved
    session_id = bare(session_id)
    stored = recorded(session_id, root).get("kind")
    if stored in PREFIXES:
        return stored
    caller = current_session(environ)
    if caller and caller[0] in PREFIXES and caller[1] == session_id:
        return caller[0]
    return "claude"


@contextmanager
def listening(session_id: str, *, kind: str | None = None, root: Path | None = None,
              environ: dict | None = None) -> Iterator[Callable[[], list[dict]] | None]:
    """Hold the session's waiter lock and keep its record current, as `ding inbox --wait` and `ding watch` do.

    Yields a check that returns the unread messages once the inbox has changed (and stamps the heartbeat), or None
    when another waiter already holds the lock. Senders see the session as listening while this is held.
    """
    environ = os.environ if environ is None else environ
    resolved_kind = _waiter_kind(session_id, kind, root, environ)
    session_id = bare(session_id)
    inbox, lock, _ = paths(session_id, root)
    _ensure(inbox.parent)
    with os.fdopen(os.open(lock, os.O_CREAT | os.O_RDWR, 0o600), "r+") as handle:
        deadline = time.monotonic() + 2
        while True:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                # A sender's liveness probe holds the lock for an instant; only a waiter holds it for long.
                if time.monotonic() >= deadline:
                    yield None
                    return
                time.sleep(0.05)
        extra = {"kind": resolved_kind}
        if resolved_kind == "agy":
            app_data_dir = environ.get("ANTIGRAVITY_APP_DATA_DIR")
            if app_data_dir:
                extra["app_data_dir"] = app_data_dir
        else:
            extra["transcript_id"] = environ.get("CLAUDE_CODE_SESSION_ID")
        _record(session_id, root, pid=os.getpid(), cwd=os.getcwd(), started_ns=time.time_ns(), stopped_ns=None, **extra)
        seen, beat = None, time.monotonic()

        def check() -> list[dict]:
            nonlocal seen, beat
            if time.monotonic() - beat >= HEARTBEAT_SECONDS:
                beat = time.monotonic()
                _record(session_id, root, seen_ns=time.time_ns())
            try:
                stat = inbox.stat()
                size = (stat.st_size, stat.st_mtime_ns)
            except FileNotFoundError:
                size = None
            if size == seen:
                return []
            seen = size
            return pending(session_id, root)

        try:
            yield check
        finally:
            _record(session_id, root, stopped_ns=time.time_ns())


def wait(session_id: str, *, block: bool = True, show_all: bool = False, poll: float = 1.0,
         root: Path | None = None, out=None, environ: dict | None = None, kind: str | None = None) -> int:
    """Print unread messages and mark them read; with block, first wait until one arrives."""
    out = out or sys.stdout
    inbox, _, _ = paths(session_id, root)
    _ensure(inbox.parent)
    if show_all:
        messages = [event for event in events(inbox) if event.get("event") == "message"]
        print(render(messages) or "no messages", file=out)
        return 0
    if not block:
        messages = pending(session_id, root)
        if not messages or not show(session_id, messages, out, root):
            print("no unread messages", file=out)
        return 0
    with listening(session_id, kind=kind, root=root, environ=environ) as check:
        if check is None:
            print(f"ding: another `ding inbox --wait` or `ding watch` already runs for {bare(session_id)}",
                  file=sys.stderr)
            return 1
        try:
            while True:
                messages = check()
                if messages and show(session_id, messages, out, root):
                    return 0
                time.sleep(poll)
        except KeyboardInterrupt:
            return 130
