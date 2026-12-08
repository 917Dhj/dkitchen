"""The worktrees and copies each ticket owns, kept so `ding close` can remove them.

`ding claim` registers the executor's linked worktree, and `ding own` any other copy a tool made for a ticket.
Each entry is a line of ``$XDG_STATE_HOME/ding/copies.jsonl``:
``{"ticket": "OWNER/REPO#N", "path": "/abs/path", "kind": "worktree" | "dir", "recorded_by": "<session id>"}``.
Only registered paths are ever removed.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from dkitchen import ding, inbox
from dkitchen.config import Config
from dkitchen.orchestrate import call, fail

KINDS = ("worktree", "dir")


def registry_path() -> Path:
    return inbox.state_root().parent / "copies.jsonl"


def entries() -> list[dict]:
    return [entry for entry in inbox.events(registry_path())
            if entry.get("kind") in KINDS and isinstance(entry.get("ticket"), str)
            and isinstance(entry.get("path"), str) and os.path.isabs(entry["path"])]


def record(ticket: str, path: Path, kind: str, recorded_by: str) -> bool:
    """Register path for the ticket; False when it already was."""
    entry = {"ticket": ticket, "path": str(path), "kind": kind, "recorded_by": recorded_by}
    registry = registry_path()
    with inbox._locked(registry):
        if any(old["ticket"] == ticket and old["path"] == entry["path"] for old in entries()):
            return False
        inbox._append(registry, entry)
    return True


def drop(done: list[dict]) -> None:
    registry = registry_path()
    with inbox._locked(registry):
        temporary = registry.with_suffix(".jsonl.tmp")
        temporary.write_text("".join(json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n"
                                     for entry in entries() if entry not in done), encoding="utf-8")
        os.replace(temporary, registry)


def linked_worktree(path: Path) -> Path | None:
    """The top of the linked worktree holding path; None outside Git, or in a repository's main checkout."""
    result = subprocess.run(["git", "-C", str(path), "rev-parse", "--show-toplevel"],
                            capture_output=True, text=True, timeout=10, check=False)
    if result.returncode or not result.stdout.strip():
        return None
    top = Path(result.stdout.strip()).resolve()
    return top if top in ding.worktrees(top)[1:] else None


def register_worktree(ticket: str, cwd: Path, recorded_by: str) -> None:
    """Register the worktree the executor works in, if it is one; a failure only warns."""
    try:
        tree = linked_worktree(cwd)
        if tree is not None and record(ticket, tree, "worktree", recorded_by):
            print(f"ding: registered worktree {tree} for {ticket}; `ding close` removes it", file=sys.stderr)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"ding: could not register the worktree of {cwd} for {ticket}: {exc}", file=sys.stderr)


def protected(path: Path) -> str | None:
    if path.is_symlink():
        return "is a symbolic link"
    if (path / ".git").is_dir():
        return "is a main checkout"
    return None


def own(args, settings: Config) -> int:
    path = Path(args.path).expanduser().absolute()
    if not path.is_dir() and not path.is_symlink():
        return fail(f"{path} is not an existing directory")
    if reason := protected(path):
        return fail(f"{path} {reason}; it cannot be registered")
    path = path.resolve()
    caller = inbox.current_session()
    ticket = f"{settings.kitchen_repo()}#{args.ticket}"
    kind = "worktree" if linked_worktree(path) == path else "dir"
    registered = record(ticket, path, kind, caller[1] if caller else "shell")
    print(f"ding: {'registered' if registered else 'already registered'} {kind} {path} for {ticket}",
          file=sys.stderr)
    return 0


def dirty(path: Path) -> bool:
    result = subprocess.run(["git", "-C", str(path), "status", "--porcelain"],
                            capture_output=True, text=True, timeout=60, check=False)
    return bool(result.returncode or result.stdout.strip())


def plan(entry: dict, registered: list[dict]) -> tuple[str, str]:
    """What closing does with one registered copy: ("remove" | "gone" | "share" | "keep", why)."""
    path = Path(entry["path"])
    if not path.exists() and not path.is_symlink():
        return "gone", "no longer exists"
    if reason := protected(path):
        return "keep", reason
    if Path.cwd().resolve().is_relative_to(path):
        return "keep", "holds the current directory"
    others = sorted({other["ticket"] for other in registered
                     if other["path"] == entry["path"] and other["ticket"] != entry["ticket"]})
    if others:
        return "share", f"also registered to {', '.join(others)}"
    if entry["kind"] == "worktree" and dirty(path):
        return "keep", "has uncommitted or untracked files"
    return "remove", ""


def remove(entry: dict) -> str | None:
    """Delete the copy; the reason it stayed, or None."""
    path = Path(entry["path"])
    try:
        if entry["kind"] == "dir":
            shutil.rmtree(path)
            return None
        result = subprocess.run(["git", "-C", str(ding.worktrees(path)[0]), "worktree", "remove", str(path)],
                                capture_output=True, text=True, timeout=120, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return str(exc)
    return (result.stderr.strip().splitlines() or [f"git exited {result.returncode}"])[-1] if result.returncode else None


def archive_agy_owners(repo: str, number: int) -> None:
    """Archive any Antigravity Desktop executor conversations that owned this ticket; best effort."""
    from dkitchen import agy
    if not agy.available():
        return
    try:
        owners = ding.ticket_owners(repo, number)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"ding: could not look up agy owners to archive for {repo}#{number}: {exc}", file=sys.stderr)
        return
    for owner in owners:
        if inbox.kind_of(owner) != "agy":
            continue
        conv = agy.get_conversation(owner)
        if conv is not None and agy.conversation_archived(conv):
            continue
        try:
            agy.archive_conversation(owner)
        except RuntimeError as exc:
            print(f"ding: could not archive {owner}: {exc}", file=sys.stderr)
        else:
            print(f"archived {owner}")


def close(args, settings: Config) -> int:
    repo = settings.kitchen_repo()
    ticket = f"{repo}#{args.ticket}"
    owners = ding.live_ticket_owners(repo, args.ticket, args.socket)
    if owners:
        named = ", ".join(f"{owner['id']} ({owner.get('name') or 'unnamed'})" for owner in owners)
        return fail(f"{ticket} has an executor that is still working: {named}; close it once that session is "
                    "archived or has stopped")
    if args.dry_run:
        print(f"would close {ticket}")
    else:
        command = ["gh", "issue", "close", str(args.ticket), "--repo", repo]
        result = call(settings, *command, *(["--comment", args.comment] if args.comment else []))
        if result.returncode:
            return fail(f"could not close {ticket}: {result.stderr.strip() or result.returncode}")
        print(f"closed {ticket}")
        archive_agy_owners(repo, args.ticket)
    registered = entries()
    released = []
    for entry in (entry for entry in registered if entry["ticket"] == ticket):
        action, why = plan(entry, registered)
        if action == "remove" and not args.dry_run:
            why = remove(entry)
            action = "keep" if why else "removed"
        if action != "keep":
            released.append(entry)
        verb = {"remove": "would remove", "removed": "removed", "gone": "dropped", "share": "kept", "keep": "kept"}[action]
        print(f"{verb} {entry['kind']} {entry['path']}" + (f": {why}" if why else ""))
    if released and not args.dry_run:
        drop(released)
    return 0
