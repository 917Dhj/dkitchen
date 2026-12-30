"""The worktrees and copies each ticket owns, kept so `ding close` can remove them.

`ding claim` registers the executor's linked worktree, and `ding own` any other copy a tool made for a ticket.
Each entry is a line of ``$XDG_STATE_HOME/ding/copies.jsonl``:
``{"ticket": "OWNER/REPO#N", "path": "/abs/path", "kind": "worktree" | "dir", "recorded_by": "<session id>"}``.
Only registered paths are ever removed.
"""
from __future__ import annotations

from dataclasses import dataclass
import fcntl
import fnmatch
import hashlib
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from typing import NamedTuple

from dkitchen import ding, inbox, kitchens, orca
from dkitchen.config import Config, validate_scratch_root
from dkitchen.orchestrate import call, fail

KINDS = ("worktree", "dir")
DISPOSABLE_DIRTY = (".pytest_cache", "__pycache__")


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


def shared_main_checkout(cwd: Path) -> bool:
    """Classify an exact Git root without enumerating every worktree on the main path."""
    result = subprocess.run(["git", "-C", str(cwd), "rev-parse", "--show-toplevel", "--git-dir", "--git-common-dir"],
                            capture_output=True, text=True, timeout=10, check=False)
    paths = result.stdout.splitlines()
    if not result.returncode and len(paths) == 3 and Path(paths[0]).resolve() == cwd:
        if (cwd / paths[1]).resolve() == (cwd / paths[2]).resolve():
            return True
        if cwd in ding.worktrees(cwd)[1:]:
            return False
    raise ValueError("Orca dispatch needs the root of a Git main checkout or linked worktree")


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


def _matches_ignore(rel: str, patterns: tuple[str, ...]) -> bool:
    clean = rel.rstrip("/")
    parts = Path(clean).parts
    for pattern in patterns:
        norm = pattern.rstrip("/")
        if not norm:
            continue
        if (clean == norm or clean.startswith(norm + "/")
                or fnmatch.fnmatch(clean, norm)
                or any(part == norm or fnmatch.fnmatch(part, norm) for part in parts)):
            return True
    return False


def _is_main_checkout_symlink(worktree: Path, rel: str, main: Path | None) -> bool:
    candidate = worktree / rel.rstrip("/")
    if not candidate.is_symlink():
        return False
    if main is None:
        return False
    main_counterpart = main / rel.rstrip("/")
    try:
        target = candidate.resolve()
        if main_counterpart.exists() and target == main_counterpart.resolve():
            return True
        if target == main_counterpart:
            return True
    except OSError:
        return False
    return False


def _inspect_dirty(path: Path, ignore: tuple[str, ...] = ()) -> tuple[bool, list[str]]:
    """Return (has_real_dirty_entries, disposable_untracked_rel_paths)."""
    result = subprocess.run(["git", "-C", str(path), "-c", "core.quotePath=false", "status", "--porcelain"],
                            capture_output=True, text=True, timeout=60, check=False)
    if result.returncode:
        return True, []
    lines = [line for line in result.stdout.splitlines() if line]
    if not lines:
        return False, []
    patterns = (*DISPOSABLE_DIRTY, *ignore)
    main: Path | None = None
    try:
        trees = ding.worktrees(path)
        if trees:
            main = trees[0]
    except (OSError, subprocess.SubprocessError):
        main = None
    disposable: list[str] = []
    for line in lines:
        status = line[:2]
        rel = line[3:]
        if status != "??":
            return True, []
        if _matches_ignore(rel, patterns) or _is_main_checkout_symlink(path, rel, main):
            disposable.append(rel.rstrip("/"))
        else:
            return True, []
    return False, disposable


def dirty(path: Path, ignore: tuple[str, ...] = ()) -> bool:
    has_dirty, _ = _inspect_dirty(path, ignore=ignore)
    return has_dirty


def plan(entry: dict, registered: list[dict], *, ignore_dirty: tuple[str, ...] = ()) -> tuple[str, str]:
    """What closing does with one registered copy: ("remove" | "gone" | "share" | "keep", why)."""
    path = Path(entry["path"])
    if not path.exists() and not path.is_symlink():
        return "gone", "no longer exists"
    if reason := protected(path):
        return "keep", reason
    if orca.protects_copy(path):
        return "keep", "cannot exclude an Orca executor worktree"
    if Path.cwd().resolve().is_relative_to(path):
        return "keep", "holds the current directory"
    others = sorted({other["ticket"] for other in registered
                     if other["path"] == entry["path"] and other["ticket"] != entry["ticket"]})
    if others:
        return "share", f"also registered to {', '.join(others)}"
    if entry["kind"] == "worktree" and dirty(path, ignore=ignore_dirty):
        return "keep", "has uncommitted or untracked files"
    return "remove", ""


def _clear_disposable(path: Path, rel_paths: list[str]) -> None:
    root = path.resolve()
    for rel in rel_paths:
        target = path / rel
        if not target.is_symlink() and not target.exists():
            continue
        if target.is_symlink() or target.is_file():
            target.unlink()
        elif target.is_dir():
            if not target.resolve().is_relative_to(root):
                continue
            shutil.rmtree(target)


def remove(entry: dict, *, ignore_dirty: tuple[str, ...] = ()) -> str | None:
    """Delete the copy; the reason it stayed, or None."""
    path = Path(entry["path"])
    try:
        if orca.protects_copy(path):
            return "cannot exclude an Orca executor worktree"
        if entry["kind"] == "dir":
            shutil.rmtree(path)
            return None
        has_dirty, disposable = _inspect_dirty(path, ignore=ignore_dirty)
        if not has_dirty and disposable:
            _clear_disposable(path, disposable)
        result = subprocess.run(["git", "-C", str(ding.worktrees(path)[0]), "worktree", "remove", str(path)],
                                capture_output=True, text=True, timeout=120, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return str(exc)
    return (result.stderr.strip().splitlines() or [f"git exited {result.returncode}"])[-1] if result.returncode else None


class ProcScan(NamedTuple):
    live_pids: list[int]
    unreadable_count: int


@dataclass(frozen=True)
class RetentionCheck:
    retention_path: Path | None = None
    until_matches: tuple[tuple[int, str], ...] = ()
    path_matches: tuple[tuple[int, str], ...] = ()
    unreadable: bool = False

    @property
    def blocks_scratch(self) -> bool:
        return self.unreadable or bool(self.until_matches) or bool(self.path_matches)


@dataclass(frozen=True)
class ScratchManifest:
    ticket: str
    path: str
    bytes: int
    manifest_sha256: str
    unreadable_procs: int = 0


def _vnode_path(path: Path) -> str | None:
    """Canonical on-disk casing for `path` on macOS (case-insensitive APFS), or None."""
    getpath = getattr(fcntl, "F_GETPATH", None)
    if getpath is None:
        return None
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return None
    try:
        raw = fcntl.fcntl(fd, getpath, b"\0" * 1024)
        return raw.split(b"\0", 1)[0].decode("utf-8", errors="replace") or None
    except OSError:
        return None
    finally:
        os.close(fd)


def _live_pids_using_lsof(target: Path) -> ProcScan:
    """macOS fallback when `/proc` is absent: inspect open cwd/fd paths via `lsof`."""
    lsof = shutil.which("lsof")
    if lsof is None:
        return ProcScan([], 1)
    try:
        result = subprocess.run(
            [lsof, "-n", "-P", "-d", "cwd,0-2147483647", "-F", "pfn"],
            cwd="/",
            capture_output=True,
            text=True,
            errors="replace",
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ProcScan([], 1)
    stderr = (result.stderr or "").strip()
    if result.returncode == 1 and not stderr and not (result.stdout or "").strip():
        return ProcScan([], 0)
    unreadable = 1 if (result.returncode != 0 or stderr) else 0
    resolved = target.resolve()
    vnode = _vnode_path(resolved)
    raw_prefixes = (str(resolved), os.path.normpath(str(target)), *((os.path.normpath(vnode),) if vnode else ()))
    prefixes = tuple(dict.fromkeys(p.rstrip("/") for p in raw_prefixes if p))
    me = os.getpid()
    found: set[int] = set()
    current_pid: int | None = None
    for line in (result.stdout or "").splitlines():
        if not line:
            continue
        tag, value = line[0], line[1:]
        if tag == "p":
            current_pid = int(value) if value.isdigit() else None
        elif tag == "n" and current_pid is not None and current_pid != me and value.startswith("/"):
            norm = os.path.normpath(value)
            if any(norm == prefix or norm.startswith(prefix + "/") for prefix in prefixes):
                found.add(current_pid)
    return ProcScan(sorted(found), unreadable)


def live_pids_using(target: Path, proc_root: Path = Path("/proc")) -> ProcScan:
    """Return `(live_pids, unreadable_count)` for processes whose cwd or open fds resolve inside `target`.

    Processes whose `/proc/<pid>/cwd` or `/proc/<pid>/fd` cannot be read (e.g. due to ptrace/permission
    restrictions) are counted in `unreadable_count` rather than silently treated as not using `target`.
    """
    if not proc_root.is_dir():
        if sys.platform == "darwin" and proc_root == Path("/proc"):
            return _live_pids_using_lsof(target)
        return ProcScan([], 0)
    resolved = target.resolve()
    me = os.getpid()
    found: list[int] = []
    unreadable_count = 0
    try:
        pid_entries = list(proc_root.iterdir())
    except OSError:
        return ProcScan([], 1)
    for pid_dir in pid_entries:
        if not pid_dir.name.isdigit():
            continue
        pid = int(pid_dir.name)
        if pid == me:
            continue
        used = False
        unreadable = False
        try:
            cwd = Path(os.readlink(pid_dir / "cwd"))
            if cwd.is_relative_to(resolved):
                used = True
        except (FileNotFoundError, ProcessLookupError):
            pass
        except OSError:
            unreadable = True
        if not used:
            fd_dir = pid_dir / "fd"
            try:
                fds = list(fd_dir.iterdir())
            except (FileNotFoundError, ProcessLookupError):
                fds = []
            except OSError:
                fds = []
                unreadable = True
            for fd in fds:
                try:
                    link = Path(os.readlink(fd))
                    if link.is_relative_to(resolved):
                        used = True
                        break
                except (FileNotFoundError, ProcessLookupError):
                    continue
                except OSError:
                    unreadable = True
        if used:
            found.append(pid)
        elif unreadable:
            unreadable_count += 1
    return ProcScan(sorted(found), unreadable_count)


def retention_until_matches(retention_path: Path, ticket: int) -> list[tuple[int, str]]:
    """Return (lineno, text) for lines with `until:` (or `"until":`) referencing `#<ticket>`."""
    if not retention_path.is_file():
        return []
    pattern = re.compile(rf"""(?<![0-9A-Za-z_])["']?until["']?\s*:.*(?<![0-9A-Za-z])#{ticket}(?!\d)""", re.IGNORECASE)
    matches = []
    for lineno, line in enumerate(retention_path.read_text(encoding="utf-8").splitlines(), 1):
        if pattern.search(line):
            matches.append((lineno, line.strip()))
    return matches


def retention_path_matches(retention_path: Path, paths: tuple[str, ...]) -> list[tuple[int, str]]:
    """Return (lineno, text) for lines referencing any of `paths` (exact or subpath, without prefix collisions)."""
    if not paths or not retention_path.is_file():
        return []
    patterns = [
        re.compile(rf"(?<![0-9A-Za-z_./-]){re.escape(p)}(?=$|/|[^0-9A-Za-z_.-])")
        for p in dict.fromkeys(p.rstrip("/") for p in paths if p and p.rstrip("/"))
    ]
    if not patterns:
        return []
    matches = []
    for lineno, line in enumerate(retention_path.read_text(encoding="utf-8").splitlines(), 1):
        if any(pattern.search(line) for pattern in patterns):
            matches.append((lineno, line.strip()))
    return matches


def scratch_ticket_path(scratch_root: str, repo: str, ticket_number: int) -> tuple[Path, Path]:
    """Validate `scratch_root` and resolve `(root_path, <scratch_root>/<owner>/<repo>/<ticket>)`."""
    root_path = validate_scratch_root(scratch_root)
    if not kitchens.REPO.fullmatch(repo):
        raise ValueError(f"invalid repository name for scratch path: {repo!r}")
    owner, name = repo.split("/", 1)
    if owner in {".", ".."} or name in {".", ".."}:
        raise ValueError(f"invalid repository name for scratch path: {repo!r}")
    return root_path, root_path / owner / name / str(ticket_number)


def scratch_manifest_sha256(ticket: str, path: str, size_bytes: int) -> str:
    """Deterministic SHA-256 over the canonical cleanup manifest (ticket, path, bytes)."""
    payload = json.dumps(
        {"bytes": size_bytes, "path": path, "ticket": ticket},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _directory_bytes(root: Path) -> int:
    total = 0
    seen_inodes: set[tuple[int, int]] = set()
    for dirpath, _dirnames, filenames in os.walk(root, followlinks=False):
        for name in filenames:
            entry = Path(dirpath) / name
            try:
                st = entry.lstat()
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode):
                if st.st_nlink > 1:
                    key = (st.st_dev, st.st_ino)
                    if key in seen_inodes:
                        continue
                    seen_inodes.add(key)
                total += st.st_size
    return total


def _check_retention(settings: Config, ticket_number: int, scratch_refs: tuple[str, ...] = ()) -> RetentionCheck:
    if not settings.storage.retention_file:
        return RetentionCheck()
    raw = Path(settings.storage.retention_file).expanduser()
    retention_path = raw if raw.is_absolute() else settings.root / raw
    try:
        until = retention_until_matches(retention_path, ticket_number)
        path_hits = retention_path_matches(retention_path, scratch_refs)
    except (OSError, UnicodeDecodeError) as exc:
        print(f"ding: could not read retention file {retention_path}: {exc}", file=sys.stderr)
        return RetentionCheck(retention_path=retention_path, unreadable=True)
    if until:
        print(f"ding: retention file {retention_path} has {len(until)} `until:` row(s) referencing #{ticket_number}:",
              file=sys.stderr)
        for lineno, line in until:
            print(f"  line {lineno}: {line}", file=sys.stderr)
    if path_hits:
        print(f"ding: retention file {retention_path} has {len(path_hits)} row(s) referencing scratch for #{ticket_number}:",
              file=sys.stderr)
        for lineno, line in path_hits:
            print(f"  line {lineno}: {line}", file=sys.stderr)
    return RetentionCheck(retention_path=retention_path, until_matches=tuple(until), path_matches=tuple(path_hits))


def _report_scratch_manifest(
    settings: Config,
    repo: str,
    ticket_number: int,
    registered_paths: set[str],
    retention: RetentionCheck,
    resolved_pair: tuple[Path, Path] | None = None,
) -> ScratchManifest | None:
    """Inspect `<scratch_root>/<owner>/<repo>/<ticket>` and emit an approval manifest without deleting anything."""
    if not settings.storage.scratch_root:
        return None
    if resolved_pair is None:
        try:
            root_path, scratch = scratch_ticket_path(settings.storage.scratch_root, repo, ticket_number)
        except ValueError as exc:
            print(f"ding: skipping scratch manifest: {exc}", file=sys.stderr)
            return None
    else:
        root_path, scratch = resolved_pair
    if not scratch.exists() and not scratch.is_symlink():
        return None
    if reason := protected(scratch):
        print(f"kept scratch {scratch}: {reason}")
        return None
    if not scratch.is_dir():
        print(f"kept scratch {scratch}: is not a directory")
        return None
    root_resolved = root_path.resolve()
    resolved = scratch.resolve()
    if not resolved.is_relative_to(root_resolved) or resolved == root_resolved:
        print(f"kept scratch {scratch}: resolves outside scratch_root {root_resolved}")
        return None
    if str(resolved) in registered_paths:
        return None
    if retention.blocks_scratch:
        if retention.unreadable:
            print(f"skipped scratch {resolved}: retention file {retention.retention_path} could not be read")
        else:
            print(f"skipped scratch {resolved}: referenced by retention file {retention.retention_path}")
        return None
    if Path.cwd().resolve().is_relative_to(resolved):
        print(f"kept scratch {resolved}: holds the current directory")
        return None
    live_pids, unreadable_count = live_pids_using(resolved)
    if live_pids:
        listed = ", ".join(str(pid) for pid in live_pids[:5])
        extra = f"; unreadable_procs: {unreadable_count}" if unreadable_count else ""
        print(f"kept scratch {resolved}: in use by live process(es): {listed}{extra}")
        return None
    ticket = f"{repo}#{ticket_number}"
    size_bytes = _directory_bytes(resolved)
    digest = scratch_manifest_sha256(ticket, str(resolved), size_bytes)
    manifest = ScratchManifest(
        ticket=ticket,
        path=str(resolved),
        bytes=size_bytes,
        manifest_sha256=digest,
        unreadable_procs=unreadable_count,
    )
    print("scratch cleanup manifest (not deleted; user approval required):")
    print(f"  ticket: {manifest.ticket}")
    print(f"  path: {manifest.path}")
    print(f"  bytes: {manifest.bytes}")
    print(f"  manifest_sha256: {manifest.manifest_sha256}")
    if manifest.unreadable_procs > 0:
        source = "these /proc processes" if Path("/proc").is_dir() else "running processes"
        print(f"  unreadable_procs: {manifest.unreadable_procs} "
              f"(could not inspect {source}; do not assume idle, verify before cleanup)")
        print(f"ding: scratch {manifest.path}: unreadable_procs: {manifest.unreadable_procs}; "
              "cannot confirm no process is using this directory", file=sys.stderr)
    print(f"  approval: 批准清理 / 清单 SHA-256: {manifest.manifest_sha256} / 目录: {manifest.path}")
    return manifest


def _format_owner(owner: dict) -> str:
    owner_id = owner["id"]
    name = owner.get("name")
    return f"{owner_id} ({name})" if name and name != owner_id else owner_id


def _copy_working_owners(entry: dict, working: list[dict]) -> list[dict]:
    """Working owners responsible for keeping `entry`."""
    if not working:
        return []
    recorded_by = entry.get("recorded_by")
    if isinstance(recorded_by, str) and recorded_by:
        matched = [owner for owner in working if owner["id"] == recorded_by or inbox.bare(owner["id"]) == recorded_by]
        if matched:
            return matched
    return working


def archive_agy_owners(
    repo: str,
    number: int,
    *,
    owners: list[str] | None = None,
    skip: set[str] | frozenset[str] = frozenset(),
) -> None:
    """Archive any idle Antigravity Desktop executor conversations that owned this ticket; best effort."""
    from dkitchen import agy
    if not agy.available():
        return
    if owners is None:
        try:
            owners = ding.ticket_owners(repo, number)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            print(f"ding: could not look up agy owners to archive for {repo}#{number}: {exc}", file=sys.stderr)
            return
    for owner in owners:
        if inbox.kind_of(owner) != "agy" or owner in skip:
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


def archive_codex_owners(idle_codex: list[dict], *, dry_run: bool = False) -> None:
    """Archive idle/notLoaded Codex owners of a closed ticket via App Server `thread/archive`; best effort."""
    if not idle_codex:
        return
    if dry_run:
        for owner in idle_codex:
            print(f"would archive {_format_owner(owner)}")
        return
    by_socket: dict[str, list[dict]] = {}
    for owner in idle_codex:
        by_socket.setdefault(owner["socket"], []).append(owner)
    for sock, group in by_socket.items():
        try:
            with ding.app_server(sock) as call:
                for owner in group:
                    label = _format_owner(owner)
                    try:
                        call("thread/archive", {"threadId": owner["id"]})
                    except (ValueError, OSError) as exc:
                        reason = " ".join(str(exc).split()) or type(exc).__name__
                        print(f"ding: could not archive {label}: {reason}", file=sys.stderr)
                    else:
                        print(f"archived {label}")
        except (ValueError, OSError) as exc:
            reason = " ".join(str(exc).split()) or type(exc).__name__
            for owner in group:
                print(f"ding: could not archive {_format_owner(owner)}: {reason}", file=sys.stderr)


def ticket_roots(repo: str, number: int, chats) -> set[Path]:
    # A shared cwd cannot identify a ticket's jobs. Use the owner, tmux
    # issue number and explicitly registered paths for those tickets.
    roots = {Path(chat.cwd).resolve() for chat in chats if chat.cwd and not chat.shared_main}
    roots.update(Path(entry["path"]).resolve() for entry in entries() if entry["ticket"] == f"{repo}#{number}")
    return roots


def _orca_close_blocker(repo: str, number: int, status: ding.TicketOwnerStatus) -> str | None:
    from dkitchen.watch import SHELLS

    for chat in status.orca_owners:
        if chat.blocker is not None:
            return f"Orca executor {chat.thread_id}: {chat.blocker}"
    if status.working:
        return "executor still working: " + ", ".join(_format_owner(owner) for owner in status.working)
    if (status.codex_unreachable or status.probe_errors or status.missing_codex
            or any(owner.get("status") not in {"idle", "notLoaded"} for owner in status.idle_codex)):
        return "could not verify all Codex owners"

    # The watch poll treats an unavailable tmux as empty. Closing needs a fresh, successful check.
    try:
        result = subprocess.run(["tmux", "list-panes", "-a", "-F",
                                 "#{session_name}\t#{pane_dead}\t#{pane_current_command}\t#{pane_current_path}"],
                                capture_output=True, text=True, timeout=1, check=False)
    except (OSError, subprocess.SubprocessError):
        return "could not verify tmux jobs"
    if result.returncode:
        if re.fullmatch(r"no server running on .+|error connecting to .+ \(No such file or directory\)",
                        result.stderr.strip()):
            return None
        return "could not verify tmux jobs"
    roots = ticket_roots(repo, number, status.orca_owners)
    for line in result.stdout.splitlines():
        fields = line.split("\t")
        if len(fields) != 4 or fields[1] not in {"0", "1"}:
            return "could not verify tmux pane"
        name, dead, command, cwd = fields
        if dead == "1" or command in SHELLS:
            continue
        if not command or not Path(cwd).is_absolute():
            return "could not verify tmux pane"
        # Linux can append " (deleted)" to the cwd of a running process.
        paths = {Path(cwd).resolve(), Path(cwd.removesuffix(" (deleted)")).resolve()}
        if re.search(rf"issue{number}(?!\d)", name) or any(path.is_relative_to(root) for path in paths for root in roots):
            return "tmux job still running"
    return None


def _suggest_worktree_cleanup(repo: str, number: int, entry: dict, registered: list[dict],
                              owners: tuple[orca.ExecutorStatus, ...]) -> None:
    path = Path(entry["path"])
    if (not path.is_dir() or protected(path) or path.resolve() != path or Path.cwd().is_relative_to(path)
            or not str(path).isprintable()):
        return
    for other in registered:
        if other is not entry:
            root = Path(other["path"]).resolve()
            if root.is_relative_to(path) or path.is_relative_to(root):
                return
    released = None
    for chat in owners:
        if chat.cwd == str(path):
            if chat.worktree_missing or chat.shared_main or chat.thread_id != entry.get("recorded_by"):
                return
            released = repo, number, chat.thread_id
    if orca.protects_copy(path, released=released):
        return
    trees = ding.worktrees(path)
    if path not in trees[1:] or not str(trees[0]).isprintable():
        return
    # git worktree remove can silently delete ignored files.
    check = subprocess.run(["git", "--no-optional-locks", "-C", str(path), "status", "--porcelain",
                            "--ignored", "--untracked-files=normal"], capture_output=True, timeout=60, check=False)
    if check.returncode or check.stdout:
        return
    scan = live_pids_using(path)
    if scan.live_pids or scan.unreadable_count:
        return
    print("Once the commits are saved elsewhere and no processes need this worktree, you can run")
    print("  " + shlex.join(["git", "-C", str(trees[0]), "worktree", "remove", str(path)]))


def close(args, settings: Config) -> int:
    repo = settings.kitchen_repo()
    ticket = f"{repo}#{args.ticket}"
    owner_status = None
    try:
        owners = ding.ticket_owners(repo, args.ticket)
        if args.dry_run or ding.orca_owner_threads(repo, args.ticket, owners):
            owner_status = ding.inspect_ticket_owners(repo, args.ticket, args.socket, owners=owners)
            if owner_status.orca_owners and (reason := _orca_close_blocker(repo, args.ticket, owner_status)):
                return fail(f"cannot close {ticket}: {reason}")
            for chat in owner_status.orca_owners:
                manual = chat.state == orca.MANUAL_RELEASE
                if manual:
                    row = ding.dispatch_record(repo, args.ticket)
                    if not row or ding.outstanding_messages(row):
                        return fail(f"cannot close {ticket}: unresolved Worker messages")
                if ((manual or chat.worktree_missing or chat.receipt_runtime)
                        and orca.executor_status(repo, args.ticket, chat.thread_id) != chat):
                    return fail(f"cannot close {ticket}: Orca Worker changed during verification")
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        return fail(f"could not verify owners for {ticket}: {exc}")
    if args.dry_run:
        print(f"would close {ticket}")
    else:
        command = ["gh", "issue", "close", str(args.ticket), "--repo", repo]
        result = call(settings, *command, *(["--comment", args.comment] if args.comment else []))
        if result.returncode:
            return fail(f"could not close {ticket}: {result.stderr.strip() or result.returncode}")
        print(f"closed {ticket}")
    if owner_status is None:
        # A native executor can start work while gh is closing the ticket.
        try:
            owner_status = ding.inspect_ticket_owners(repo, args.ticket, args.socket)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            print(f"ding: keeping sessions and copies for {ticket}: {exc}", file=sys.stderr)
            return 0
    unverified_reason: str | None = None
    if owner_status.codex_unreachable:
        if owner_status.probe_errors:
            failed = "; ".join(owner_status.probe_errors)
            unverified_reason = f"could not verify Codex owners (failed sockets: {failed})"
        else:
            unverified_reason = "could not check Codex owners (App Server unreachable)"
    if owner_status.orca_owners:
        print(f"keep all sessions and registered copies for {ticket} (Orca executor)")
    else:
        working_ids = {owner["id"] for owner in owner_status.working}
        if not args.dry_run:
            archive_agy_owners(repo, args.ticket, owners=owner_status.owners, skip=working_ids)
        archive_codex_owners(owner_status.idle_codex, dry_run=args.dry_run)
    scratch_pair: tuple[Path, Path] | None = None
    scratch_invalid = False
    scratch_refs: tuple[str, ...] = ()
    if settings.storage.scratch_root:
        try:
            scratch_pair = scratch_ticket_path(settings.storage.scratch_root, repo, args.ticket)
        except ValueError as exc:
            print(f"ding: skipping scratch manifest: {exc}", file=sys.stderr)
            scratch_invalid = True
        else:
            _, scratch = scratch_pair
            owner, name = repo.split("/", 1)
            refs = [str(scratch), f"{owner}/{name}/{args.ticket}"]
            if scratch.exists() and not scratch.is_symlink():
                refs.append(str(scratch.resolve()))
            scratch_refs = tuple(dict.fromkeys(refs))
    retention = _check_retention(settings, args.ticket, scratch_refs=scratch_refs)
    registered = entries()
    released = []
    ignore_dirty = settings.storage.ignore_dirty
    registered_paths = set()
    for entry in (entry for entry in registered if entry["ticket"] == ticket):
        registered_paths.add(str(Path(entry["path"]).resolve()) if Path(entry["path"]).exists() else entry["path"])
        if owner_status.orca_owners:
            path = entry["path"]
            print(f"kept registration for {entry['kind']} {path if path.isprintable() else repr(path)}")
            if (not args.dry_run and entry["kind"] == "worktree"
                    and not retention.unreadable and not retention.until_matches):
                try:
                    _suggest_worktree_cleanup(repo, args.ticket, entry, registered, owner_status.orca_owners)
                except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                    print(f"ding: could not check worktree for cleanup: {exc}", file=sys.stderr)
            continue
        blockers = _copy_working_owners(entry, owner_status.working)
        if blockers:
            named = ", ".join(_format_owner(owner) for owner in blockers)
            action, why = "keep", f"executor still working: {named}"
        elif unverified_reason:
            action, why = "keep", unverified_reason
        else:
            action, why = plan(entry, registered, ignore_dirty=ignore_dirty)
            if action == "remove" and not args.dry_run:
                why = remove(entry, ignore_dirty=ignore_dirty)
                action = "keep" if why else "removed"
        if action != "keep":
            released.append(entry)
        verb = {"remove": "would remove", "removed": "removed", "gone": "dropped", "share": "kept", "keep": "kept"}[action]
        print(f"{verb} {entry['kind']} {entry['path']}" + (f": {why}" if why else ""))
    if released and not args.dry_run:
        drop(released)
    if not scratch_invalid:
        _report_scratch_manifest(settings, repo, args.ticket, registered_paths, retention, resolved_pair=scratch_pair)
    return 0
