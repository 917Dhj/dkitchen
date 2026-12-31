"""Watch for role activity without model calls. Native watches print one batch and exit.
Orca Bot watches queue each batch in the role inbox. With --until-ready they exit on queued mail.

Wakes on:
- executor comments whose status is not "in progress", or whose "waiting on" names a role or the user;
- (orchestrator) missed Worker wakes after repeated check failures or an Orca runtime change, once per run;
- idle executors still marked "in progress", after [watch] idle_minutes with no running job;
- Claude Code executors still marked "in progress" whose `ding inbox --wait` has been gone for
  [watch] executor_listener_minutes, once per executor comment;
- (orchestrator) another standing role on Claude Code or agy whose inbox has held an unread `ding send` message for
  [watch] executor_listener_minutes while nothing reads it, once per oldest unread message;
- messages in the calling session's own inbox: a watch run in a Claude Code or agy session holds that session's
  `ding inbox` listener, so `ding send --role` reaches a standing role through its watch, and a message ends the
  watch at once, printed and marked read, without advancing the state;
- unanswered designer/verifier requests older than [watch] design_answer_minutes, once per executor comment;
- comments from the user (no role signature);
- a ticket finishing (an executor `done` status, or closed) while another open ticket's latest executor status
  names it as `#N` in its waiting field, once per waiting ticket and finished ticket (a waiter whose latest
  status is done or paused is skipped; a ticket closed as not planned or a duplicate is reported as closed);
- status labels being added, and newly opened PRs;
- stalled lines, at most once a day each: open draft PRs, and in-progress tickets whose status names no wait,
  not updated for --stalled-hours;
- stale tickets: no newer status label, last comment an executor "in progress" older than --stale-hours,
  no running `ding run` for the ticket, and no live tmux job whose session name holds issue<N>;
- the stdout of a [watch] commands entry for the watched role, run from the checkout on its own interval: nonempty
  output ends the watch with that text, once until the output changes or goes empty; a command that fails or
  times out is reported once on stderr and retried on its interval.
On tickets labelled awaiting-user, executor comments wake only for blocked, done, and waiting on design,
or when their "waiting on" names the orchestrator, designer, or verifier.
In orchestrator mode, a verifier comment wakes only when it carries the `changes` verdict line of
`ding review --ticket`; other verifier comments are listed in the next batch for reference.
The state file keeps the time already reported, so rerunning the same command loses nothing.
One watch runs per state file; a second one exits at once.
With --for NAME, executor requests and explicit handoffs to that role wake; designer rulings do not.
Aliases and width-normalized names share the longest-name match. Configured paused executors never wake --for.
Awaiting-user labels always suppress idle/stale checks; other status labels suppress only when newer than the comment.
Role names, status words, and labels come from .dkitchen.toml.
When `ding role take` recorded a holder for the watched role (the orchestrator without --for), a watch from another
session refuses to start, and a running one exits once another session takes the role.
"""
from __future__ import annotations

from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, nullcontext
from contextvars import ContextVar, copy_context
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import itertools
import json
import math
import os
from pathlib import Path
import random
import re
import shlex
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
from typing import TypeVar
import unicodedata
from urllib.parse import quote, unquote
from uuid import uuid4

from dkitchen import github, inbox, kitchens, truncate
from dkitchen.config import Config, Sessions

SHELLS = {"bash", "sh", "zsh", "dash", "fish"}
# A qualified owner may start with digits. Match it before a bare PR number.
PR_NAMED = re.compile(r"(?<![A-Za-z])PR\s+([\w.-]+/[\w.-]+)#(\d+)|https://github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)"
                      r"|(?<![A-Za-z])PR\s*#?\s*(\d+)")
VIEWER: list[str] = []  # the gh login, read once: in a split kitchen, the user's and the agents' code repo account
COMMAND_TIMEOUT = 120  # seconds a [watch] commands entry may run before it counts as failed
INBOX_POLL_SECONDS = 1.0  # how often a watch holding its session's inbox looks for peer messages, during polls too
STALLED_EVERY_HOURS = 24  # the orchestrator's watch reports each stalled item at most once a day
DONE_STALLED_HOURS = 24  # open tickets marked done untouched for this long appear under stalled:
COMMENT_PREFETCH_WORKERS = 4  # bounded concurrent comment-page prefetch during waits/polls
WAITER_LOOKBACK_DAYS = 7  # older inbox records are not rechecked; a silent executor was reported long before
TICKET_NAMED = re.compile(r"(?<![A-Za-z0-9_/#])#([1-9]\d*)(?!\d)")
RECENT: ContextVar[dict[tuple, object] | None] = ContextVar("RECENT", default=None)
CACHE_TTL: ContextVar[float] = ContextVar("CACHE_TTL", default=0.0)
BOT_NOTIFICATION: ContextVar[bool] = ContextVar("BOT_NOTIFICATION", default=False)
ISSUE_AUTHOR_TTL = 7 * 86400
T = TypeVar("T")


@contextmanager
def poll_scope(ttl: float = 0.0):
    recent_token = RECENT.set({})
    ttl_token = CACHE_TTL.set(ttl)
    try:
        yield
    finally:
        CACHE_TTL.reset(ttl_token)
        RECENT.reset(recent_token)


def poll_warning(message: str, summary: str) -> None:
    # agy includes stderr in task notifications. Keep command output and API errors local.
    print(summary if BOT_NOTIFICATION.get() else message, file=sys.stderr)


def cache_ttl(interval: float) -> float:
    return max(0.0, min(interval * 0.8, 60.0)) if interval > 0 else 0.0


def rate_limit_jitter() -> float:
    return random.uniform(2.0, 15.0)


def next_due(last_at: str | None, every: float) -> float:
    """Monotonic deadline for a periodic check given its persisted UTC timestamp, or 0.0 when due now."""
    if every == float("inf"):
        return float("inf")
    if not every or every <= 0 or not isinstance(last_at, str) or not last_at:
        return 0.0
    try:
        previous = datetime.fromisoformat(last_at.replace("Z", "+00:00"))
        if previous.tzinfo is None:
            return 0.0
        elapsed = (datetime.now(timezone.utc) - previous).total_seconds()
    except (TypeError, ValueError, OverflowError):
        return 0.0
    if 0 <= elapsed < every:
        return time.monotonic() + (every - elapsed)
    return 0.0


def gh(path: str):
    return github.rest_get(path, ttl=CACHE_TTL.get())


def _cached(key: tuple, fetch: Callable[[], T]) -> T:
    shared = RECENT.get()
    if shared is not None and key in shared:
        return shared[key]
    value = fetch()
    if shared is not None:
        shared[key] = value
    return value


def gh_cached(path: str):
    return _cached(("gh", path), lambda: gh(path))


def newer(path: str, field: str, since: str, pages: int = 3) -> list[dict]:
    """Pages of a newest-first listing until an item is older than `since`."""
    sep = "" if path.endswith(("?", "&")) else ("&" if "?" in path else "?")
    items = []
    for page in range(1, pages + 1):
        batch = gh_cached(f"{path}{sep}per_page=100&page={page}")
        items.extend(item for item in batch if item[field] >= since)
        if len(batch) < 100 or batch[-1][field] < since:
            break
    return items


def issue_info(repo: str, number: int) -> dict:
    """One issue payload, read once per poll."""
    return gh_cached(f"repos/{repo}/issues/{number}")


def ticket_body(repo: str, number: int) -> str:
    """The ticket's body, read once per poll."""
    return issue_info(repo, number).get("body") or ""


def recent_comments(repo: str, since: str) -> list[dict]:
    return newer(f"repos/{repo}/issues/comments?sort=updated&direction=desc", "updated_at", since)


def recent_events(repo: str, since: str) -> list[dict]:
    return newer(f"repos/{repo}/issues/events?", "created_at", since)


def viewer() -> str:
    """The login gh posts as; the kitchen's PRs and code issues are opened under it."""
    if not VIEWER:
        VIEWER.append(gh("user")["login"])
    return VIEWER[0]


def issue_author(code: str, number: int) -> str:
    """The author login of a code repo issue or PR, cached in memory and on disk."""
    def fetch() -> str:
        cache_key = f"issue-author:{code}#{number}"
        entry = github.read_cache(cache_key, ttl=ISSUE_AUTHOR_TTL)
        if entry is not None and entry.fresh and isinstance(entry.body, str) and entry.body:
            return entry.body
        login = (issue_info(code, number).get("user") or {}).get("login", "")
        if login:
            github.write_cache(cache_key, login)
        return login

    return _cached(("author", code, number), fetch)


def comment_version(comment: dict) -> str:
    # Two edits can have the same one-second timestamp and the same truncated summary.
    body = (comment.get("body") or "").encode()
    return f"{comment['html_url']}@{comment['updated_at']}:{hashlib.sha256(body).hexdigest()}"


def outside_comments(config: Config, since: str, versions: dict[str, str] | None = None) -> list[tuple[str, str, bool]]:
    """Comments by other people, since `since`, on code repo PRs and issues the kitchen's account opened.

    They wake the orchestrator; they never count as the user's words, even when they come from the user's login."""
    code, me = config.code_repo(), viewer()
    _prefetch_gh_paths([
        f"repos/{code}/issues/comments?sort=updated&direction=desc&per_page=100&page=1",
        f"repos/{code}/pulls/comments?sort=updated&direction=desc&per_page=100&page=1",
    ])
    items = newer(f"repos/{code}/issues/comments?sort=updated&direction=desc", "updated_at", since)
    items += newer(f"repos/{code}/pulls/comments?sort=updated&direction=desc", "updated_at", since)
    shared = RECENT.get()
    if shared is not None:
        author_paths = []
        seen_numbers: set[int] = set()
        for comment in items:
            if (comment.get("user") or {}).get("login", "") == me:
                continue
            number = issue_number(comment.get("issue_url") or comment.get("pull_request_url"))
            if number in seen_numbers or ("author", code, number) in shared:
                continue
            seen_numbers.add(number)
            entry = github.read_cache(f"issue-author:{code}#{number}", ttl=ISSUE_AUTHOR_TTL)
            if entry is None or not entry.fresh or not isinstance(entry.body, str) or not entry.body:
                author_paths.append(f"repos/{code}/issues/{number}")
        _prefetch_gh_paths(author_paths)
    found = []
    for comment in items:
        author = (comment.get("user") or {}).get("login", "")
        if author == me:
            continue
        number = issue_number(comment.get("issue_url") or comment.get("pull_request_url"))
        if issue_author(code, number) != me:
            continue
        edited = " (edited)" if comment["created_at"] < comment["updated_at"] else ""
        first = next((line.strip() for line in (comment.get("body") or "").splitlines() if line.strip()), "")
        line = f"{code}#{number} code repo comment by @{author}{edited}: {truncate(first, 120)} {comment['html_url']}"
        if versions is not None:
            versions[line] = comment_version(comment)
        found.append((comment["updated_at"], line, True))
    return found


def stamp(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def now() -> str:
    return stamp(datetime.now(timezone.utc))


def issue_number(url: str) -> int:
    return int(url.rstrip("/").rsplit("/", 1)[1])


def normalized(text: str) -> str:
    return unicodedata.normalize("NFKC", text)


def signature_name(prefix: str, config: Config) -> str:
    return prefix.rstrip().removesuffix(config.roles.separator.rstrip()).strip()


def designer_roles(config: Config) -> list[str]:
    names = [config.roles.designer]
    names += [signature_name(signature, config) for signature in config.designer_signatures]
    unique = {}
    for name in names:
        if name:
            unique.setdefault(normalized(name), name)
    return list(unique.values())


def role_variants(role: str, config: Config) -> set[str]:
    target = normalized(role)
    result = {target}
    for name, aliases in config.roles.aliases.items():
        group = {normalized(name), *(normalized(alias) for alias in aliases)}
        if target in group:
            result.update(group)
    return result


def role_names(config: Config) -> list[str]:
    roles = config.roles
    names = [roles.orchestrator, *designer_roles(config), roles.verifier, roles.executor,
             roles.user, *roles.aliases]
    return list({normalized(name): name for name in names}.values())


def named(text: str, role: str, config: Config, *, markers: tuple[str, ...] = (), signature: bool = False) -> bool:
    text = normalized(text)
    targets = role_variants(role, config)
    roles = config.roles
    names = role_names(config)
    choices = targets | {variant for name in names for variant in role_variants(name, config)}
    pattern = "|".join(map(re.escape, sorted(choices, key=len, reverse=True)))
    for match in re.finditer(pattern, text):
        if match.group() not in targets:
            continue
        if not markers and not signature:
            return True
        before = text[:match.start()]
        if markers and before.endswith(markers):
            return True
        if (signature and not before.rsplit("\n", 1)[-1].strip()
                and text[match.end():].startswith(normalized(roles.separator).rstrip())):
            return True
    return False


def review_line(template: str) -> str:
    """A pattern for a review comment's first line, with {sha} standing for the reviewed commit's first 8 digits."""
    return "[0-9a-fA-F]{8}".join(re.escape(part) for part in normalized(template).strip().split("{sha}"))


def signer(body: str, config: Config) -> str:
    """The role named at the start of the first line; otherwise the executor by a line starting with its
    session signature (`Codex session:`, or `Claude session:` for an executor run in Claude Code); else the user.
    A session signature quoted inside a line signs nothing."""
    roles = config.roles
    first_line = next((line for line in body.splitlines() if line.strip()), "")
    first_line = normalized(first_line)
    if config.merge.review_check and any(re.fullmatch(review_line(line), first_line.strip())
                                         for line in (config.merge.review_pass, config.merge.review_changes)):
        return roles.verifier
    first = re.sub(r"^[\s#*>]+", "", first_line)
    if (any(first_line.startswith(normalized(prefix)) or first.startswith(normalized(prefix))
            for prefix in config.designer_signatures)
            or any(first.startswith(variant + normalized(roles.separator))
                   for prefix in config.designer_signatures
                   for variant in role_variants(signature_name(prefix, config), config))):
        return roles.designer
    signed = next((name for name in (roles.verifier, roles.orchestrator)
                   if any(first.startswith(variant) for variant in role_variants(name, config))), None)
    if signed:
        return signed
    return roles.executor if re.search(r"(?m)^[ \t]*(?:Codex|Claude|Agy) session:", body) else roles.user


def changes_verdict(body: str, config: Config) -> bool:
    """Whether a verifier comment carries the `changes` verdict line that `ding review --ticket` writes as line 2."""
    lines = [line for line in body.splitlines() if line.strip()]
    return (len(lines) > 1 and signer(body, config) == config.roles.verifier
            and normalized(lines[1]).strip() == normalized(config.review.verdict_changes).strip())


def fields(body: str, config: Config) -> dict[str, str]:
    """The status block's fields, with half- or full-width colons."""
    count = len(config.status.fields)
    pairs = (re.split(r"[:：]", line, maxsplit=1) for line in body.splitlines()[:count])
    return {pair[0].strip(): pair[1].strip() for pair in pairs if len(pair) == 2}


def state_and_waiting(body: str, config: Config) -> tuple[str, str]:
    block, names = fields(body, config), config.status.fields
    return block.get(names[0], ""), block.get(names[1], "") if len(names) > 1 else ""


def executor_wakes(body: str, waiting_user: bool, config: Config) -> bool:
    state, waiting = state_and_waiting(body, config)
    status, roles = config.status, config.roles
    names = lambda *who: any(waiting_for(body, name, config) for name in who)
    kitchen = (roles.orchestrator, *designer_roles(config), roles.verifier)
    if waiting_user:
        return state in {status.blocked, status.done, status.waiting_on_design} or names(*kitchen)
    return state not in {status.in_progress, status.paused} or names(*kitchen, roles.user)


def waiting_for(body: str, role: str, config: Config) -> bool:
    _, waiting = state_and_waiting(body, config)
    if waiting.startswith(config.status.none):
        return False
    return named(waiting, role, config)


def names_role(body: str, config: Config) -> bool:
    return any(waiting_for(body, name, config) for name in role_names(config))


def design_owner(ticket: str, config: Config) -> str:
    """The designer named by the ticket body's first `[watch] design_line` line, up to a `;`; else `[roles] designer`."""
    prefix = normalized(config.watch.design_line).strip()
    for line in normalized(ticket).splitlines():
        line = line.strip()
        if line.startswith(prefix):
            value = line[len(prefix):].split(";", 1)[0]
            return next((name for name in designer_roles(config) if named(value, name, config)),
                        config.roles.designer)
    return config.roles.designer


def clears_ticket(body: str, config: Config) -> bool:
    """Whether a comment is the designer's and holds `[status] close_ok`: the designer cleared the ticket for closing."""
    phrase = config.status.close_ok
    return (bool(phrase) and signer(body, config) == config.roles.designer
            and normalized(phrase).strip() in normalized(body))


def designer_cleared(config: Config, repo: str, number: int) -> bool:
    """Whether the ticket's latest designer comment clears it for closing. Reads the ticket's comments, once per
    poll, and only when asked: the checks that ask are about to report the ticket."""
    if not config.status.close_ok:
        return False

    def fetch() -> bool:
        issue = issue_info(repo, number)
        latest = next((comment for comment in comments_backwards(repo, issue)
                       if signer(comment["body"], config) == config.roles.designer), None)
        return latest is not None and clears_ticket(latest["body"], config)

    return _cached(("cleared", repo, number), fetch)


def design_request(body: str, config: Config, ticket: str = "",
                   cleared: Callable[[], bool] = lambda: False) -> list[str]:
    """The designers an executor comment asks for: those its waiting field names; else, when it waits on design
    naming no role at all, the ticket's design owner, unless `cleared()` says the designer cleared the ticket."""
    state, _ = state_and_waiting(body, config)
    if state == config.status.paused:
        return []
    designers = [name for name in designer_roles(config) if waiting_for(body, name, config)]
    if designers or state != config.status.waiting_on_design or names_role(body, config) or cleared():
        return designers
    return [design_owner(ticket, config)]


def role_wakes(body: str, role: str, config: Config, ticket: Callable[[], str] = lambda: "",
               cleared: Callable[[], bool] = lambda: False) -> bool:
    """Whether a comment wakes `role`'s watch; `ticket` reads the ticket body and `cleared` tells whether the designer
    cleared the ticket for closing, each only when the design fallback needs it."""
    who = signer(body, config)
    if who == config.roles.designer:
        return False
    if who == config.roles.executor:
        state, _ = state_and_waiting(body, config)
        if state == config.status.paused:
            return False
        if waiting_for(body, role, config):
            return True
        variants = role_variants(role, config)
        if (state == config.status.waiting_on_design and not names_role(body, config)
                and any(variants & role_variants(name, config) for name in designer_roles(config))
                and variants & role_variants(design_owner(ticket(), config), config)
                and not cleared()):
            return True
        next_step = fields(body, config).get(config.status.fields[3], "") if len(config.status.fields) > 3 else ""
        return named(next_step, role, config, markers=handoff(config))
    return named(body, role, config, markers=("@", *handoff(config)), signature=True)


def handoff(config: Config) -> tuple[str, ...]:
    return tuple(normalized(marker) for marker in config.watch.handoff)


def summary(body: str, config: Config) -> str:
    """The status block's first two lines, or the first line when there is no block."""
    count, names = len(config.status.fields), config.status.fields[:2]
    lines = [line.strip() for line in body.splitlines() if line.strip()]
    picked = [line for line in lines[:count] if line.startswith(names)] or lines[:1]
    return truncate("; ".join(picked), 160)


def collect(config: Config, repo: str, since: str, labels_since: str, seen: set[str] | dict[str, str],
            skip: set[int], role: str | None = None, versions: dict[str, str] | None = None) -> list[tuple[str, str, bool]]:
    """Return (time, line, wakes) and record full comment identities for the cursor."""
    if versions is None:
        versions = {}
    awaiting = config.labels.awaiting_user
    external = {view.code_repo().lower(): view for view in config.code_configs() if view.split} if role is None else {}
    if role is None:
        prefetch = [
            f"repos/{repo}/issues?state=open&labels={awaiting}&per_page=100",
            f"repos/{repo}/issues/comments?sort=updated&direction=desc&per_page=100&page=1",
            f"repos/{repo}/issues/events?per_page=100&page=1",
            f"repos/{repo}/pulls?state=all&sort=created&direction=desc&per_page=100&page=1",
        ]
        for view in external.values():
            code = view.code_repo()
            prefetch += [
                f"repos/{code}/issues/comments?sort=updated&direction=desc&per_page=100&page=1",
                f"repos/{code}/pulls/comments?sort=updated&direction=desc&per_page=100&page=1",
            ]
        _prefetch_gh_paths(prefetch)
    waiting = ({issue["number"] for issue in gh_cached(f"repos/{repo}/issues?state=open&labels={awaiting}&per_page=100")}
               if role is None else set())
    verifier, user, executor = config.roles.verifier, config.roles.user, config.roles.executor
    found = []
    for comment in recent_comments(repo, since):
        number, body = issue_number(comment["issue_url"]), comment["body"]
        who = signer(body, config)
        if number in skip:
            continue
        if external and comment["created_at"] >= since:
            from dkitchen.outbound import PR_LINE
            for code, pull in PR_LINE.findall(body):
                if config.code_repositories and code.lower() not in external:
                    continue
                found.append((comment["updated_at"], f"PR {code}#{pull} opened, recorded on #{number} "
                              f"{comment['html_url']}", True))
        if role is not None:
            if not role_wakes(body, role, config, lambda: ticket_body(repo, number),
                              lambda: designer_cleared(config, repo, number)):
                continue
        elif not (who in {verifier, user} or (who == executor and executor_wakes(body, number in waiting, config))):
            continue
        kind = f"{who} edited a comment" if comment["created_at"] < comment["updated_at"] else f"{who} comment"
        listed = who == verifier and role is None
        changes = listed and changes_verdict(body, config)
        note = (f" ({config.review.verdict_changes})" if changes else
                f" ({verifier.lower()} reports separately; for reference)" if listed else "")
        line = f"#{number} {kind}{note}: {summary(body, config)} {comment['html_url']}"
        versions[line] = comment_version(comment)
        found.append((comment["updated_at"], line, changes or not listed))
    if role is None:
        for event in recent_events(repo, labels_since):
            label = (event.get("label") or {}).get("name", "")
            if event["event"] == "labeled" and label.startswith(config.labels.prefix) and event["issue"]["number"] not in skip:
                found.append((event["created_at"], f"#{event['issue']['number']} label +{label} {event['issue']['html_url']}", True))
        for pull in newer(f"repos/{repo}/pulls?state=all&sort=created&direction=desc", "created_at", since, pages=1):
            ref = f"{repo if config.code_repositories else ''}#{pull['number']}"
            found.append((pull["created_at"], f"PR {ref} opened: {truncate(pull['title'], 80)} {pull['html_url']}", True))
        for view in external.values():
            found += outside_comments(view, since, versions)

    def reported(stamp: str, line: str) -> bool:
        if line in versions and versions[line] in seen:
            return True
        # Old cursors stored rendered lines. A first poll could label an edit as a new comment.
        legacy = line
        if line in versions:
            legacy = line.replace(" edited a comment", " comment", 1).replace(" (edited): ", ": ", 1)
        return any(key in seen and (not isinstance(seen, dict) or not seen[key] or seen[key] == stamp)
                   for key in (line, legacy))

    return sorted({item for item in found if not reported(item[0], item[1])})


def board_tickets(cells: list[str], sessions: Sessions, repo: str) -> set[int]:
    name = json.loads('"' + cells[0] + '"')
    number = None if name.startswith("Orca: ") else sessions.issue_number(name, repo)
    return {number} if number is not None else {int(value) for value in re.findall(r"#(\d+)", cells[3])}


def board_running(output: str, sessions: Sessions = Sessions(), repo: str = "") -> set[int]:
    """Tickets with a running `ding run`, using template names before the board ISSUE column."""
    running = set()
    for line in output.splitlines():
        if not line.strip():
            break  # the unwrapped-process table follows a blank line
        cells = line.split("\t")
        if len(cells) >= 6 and (cells[5] == "running" or
                                cells[0].startswith("Orca: ") and cells[2] in {"working", "unknown"}):
            running.update(board_tickets(cells, sessions, repo))
    return running


def board_output(checkout: Path) -> str:
    # The ISSUE column is filled only for sessions of the repository in the current directory.
    def fetch() -> str:
        result = subprocess.run([sys.executable, "-m", "dkitchen.ding", "board", "--no-issue-lookup", "--no-head"],
                                capture_output=True, text=True,
                                timeout=120, cwd=checkout)
        if result.returncode:
            raise RuntimeError(f"ding board failed: {truncate(result.stderr.strip(), 200)}")
        return result.stdout

    return _cached(("board", str(checkout)), fetch)


def _board_output(checkout: Path) -> str:
    return _cached(("board", str(checkout)), lambda: board_output(checkout))


def running_issues(checkout: Path, sessions: Sessions = Sessions(), repo: str = "") -> set[int]:
    return board_running(_board_output(checkout), sessions, repo)


def _main_checkout(path: Path) -> Path | None:
    def resolve() -> Path | None:
        try:
            return kitchens.main_checkout(path).resolve()
        except (ValueError, OSError, subprocess.SubprocessError):
            return None

    return _cached(("main_checkout", str(path)), resolve)


def own_run(run: dict, config: Config) -> bool:
    """Whether a registered run started in a checkout or linked worktree of this kitchen."""
    checkout = _main_checkout(Path(run["cwd"]))
    if checkout is None:
        return False
    for root in (config.root, *(view.code_root for view in config.code_configs())):
        if root is None:
            continue
        if checkout == _main_checkout(root) or checkout == root.resolve():
            return True
    return False


def _issue_map(repo: str, *, raise_errors: bool = False) -> dict[str, set[int]]:
    from dkitchen import ding, orca
    shared = RECENT.get()
    key = ("issue_map", repo)
    if shared is not None and key in shared:
        return shared[key]
    if raise_errors:
        owned = ding.issue_map(repo or None, raise_errors=True)
    else:
        github.check_preflight_limit("core")
        owned = ding.issue_map(repo or None)
        if not owned:
            limit = github.cached_rate_limit("core")
            if limit is not None and limit.remaining == 0 and time.time() < limit.reset_at:
                raise github.RateLimitError("core", limit.reset_at, limit=limit.limit)
    for target in list(owned):
        if target.startswith(orca.CHAT_PREFIX):
            owned.setdefault(target.removeprefix(orca.CHAT_PREFIX), set()).update(owned[target])
    if shared is not None and (raise_errors or owned):
        shared[key] = owned
    return owned


def tmux_issues(panes: str, config: Config, repo: str = "") -> set[int]:
    """Tickets of this kitchen with a live tmux job: a pane still running something other than a shell. The ticket
    comes from issue<N> in the session name, unless the pane's pid is a running `ding run` started outside this
    kitchen. A pane without it is a `ding launch` job, tied through its pid to the run registry and so to the
    launching session, whose tickets are those whose latest owner line names it; only runs of this kitchen count."""
    named, unnamed = {}, set()
    for line in panes.splitlines():
        name, dead, command, pid = (line.split("|") + ["", "", ""])[:4]
        if dead != "0" or command in SHELLS:
            continue
        match = re.search(r"issue(\d+)", name)
        if match:
            named.setdefault(int(match.group(1)), set()).add(int(pid) if pid.isdigit() else 0)
        elif pid.isdigit():
            unnamed.add(int(pid))
    running = set()
    pids = unnamed | set().union(*named.values()) - {0}
    live = {}
    if pids:
        from dkitchen import ding
        live = {run["pid"]: run for run in ding.registered_runs()
                if run["pid"] in pids and ding.run_state(run) == "running"}
    for number, owners in named.items():
        if any(pid not in live or own_run(live[pid], config) for pid in owners):
            running.add(number)
    threads = {live[pid]["thread_id"] for pid in unnamed if pid in live and own_run(live[pid], config)}
    if threads:
        owned = _issue_map(repo)
        for thread in threads:
            running |= owned.get(thread, set())
    return running


def tmux_panes() -> str:
    """`tmux list-panes` for all sessions; empty when no tmux server is running."""
    def fetch() -> str:
        try:
            result = subprocess.run(["tmux", "list-panes", "-a", "-F",
                                     "#{session_name}|#{pane_dead}|#{pane_current_command}|#{pane_pid}"],
                                    capture_output=True, text=True, timeout=30)
        except FileNotFoundError:
            return ""
        return result.stdout if result.returncode == 0 else ""

    return _cached(("tmux",), fetch)


def _tmux_panes() -> str:
    return _cached(("tmux",), tmux_panes)


def open_issues(repo: str) -> list[dict]:
    def fetch() -> list[dict]:
        page, seen, collected = 1, set(), []
        while True:
            issues = gh(f"repos/{repo}/issues?state=open&per_page=100&page={page}")
            for issue in issues:
                if issue["number"] not in seen:
                    seen.add(issue["number"])
                    collected.append(issue)
            if len(issues) < 100:
                break
            page += 1
        return collected

    return _cached(("open_issues", repo), fetch)


def open_issue(repo: str, number: int) -> dict | None:
    """One open issue payload, reusing the poll's open_issues listing when already fetched."""
    shared = RECENT.get()
    key = ("open_issues", repo)
    if shared is not None and key in shared:
        return next((issue for issue in shared[key] if issue["number"] == number), None)
    issue = issue_info(repo, number)
    return issue if issue.get("state") == "open" else None


def _fetch_into_recent(shared: dict, pending: list[str]) -> None:
    if len(pending) <= 1:
        return
    first_error: Exception | None = None
    rate_limit_error: github.RateLimitError | None = None
    results: list[tuple[str, object]] = []
    with ThreadPoolExecutor(max_workers=min(COMMENT_PREFETCH_WORKERS, len(pending))) as pool:
        futures = [pool.submit(copy_context().run, gh, path) for path in pending]
        for path, future in zip(pending, futures):
            try:
                results.append((path, future.result()))
            except github.RateLimitError as exc:
                if rate_limit_error is None:
                    rate_limit_error = exc
            except Exception as exc:
                if first_error is None:
                    first_error = exc
    for path, value in results:
        shared[("gh", path)] = value
    if rate_limit_error is not None:
        raise rate_limit_error
    if first_error is not None:
        raise first_error


def _prefetch_gh_paths(paths: list[str]) -> None:
    """Populate `RECENT` for independent GET paths concurrently; no-op outside `poll_scope()`."""
    shared = RECENT.get()
    if shared is None:
        return
    pending = list(dict.fromkeys(path for path in paths if ("gh", path) not in shared))
    _fetch_into_recent(shared, pending)


def _prefetch_comment_pages(repo: str, requests: list[tuple[dict, int]]) -> None:
    """Populate `RECENT` for comment pages using disk-validated cache or bounded concurrent GETs."""
    shared = RECENT.get()
    if shared is None:
        return
    pending: list[str] = []
    seen: set[str] = set()
    for issue, page in requests:
        if page <= 0:
            continue
        path = f"repos/{repo}/issues/{issue['number']}/comments?per_page=100&page={page}"
        key = ("gh", path)
        if key in shared or path in seen:
            continue
        seen.add(path)
        cached = github.cached_issue_comments_page(repo, issue, page)
        if cached is not None:
            shared[key] = cached
        else:
            pending.append(path)
    _fetch_into_recent(shared, pending)


def comments_backwards(repo: str, issue: dict):
    number = issue["number"]
    last_page = (issue["comments"] + 99) // 100
    shared = RECENT.get()
    for page in range(last_page, 0, -1):
        if page == last_page - 1 and last_page > 2:
            _prefetch_comment_pages(repo, [(issue, p) for p in range(last_page - 1, 0, -1)])
        path = f"repos/{repo}/issues/{number}/comments?per_page=100&page={page}"
        key = ("gh", path)
        if shared is not None and key in shared:
            batch = shared[key]
        elif (cached := github.cached_issue_comments_page(repo, issue, page)) is not None:
            if shared is not None:
                shared[key] = cached
            batch = cached
        else:
            batch = gh_cached(path)
        yield from reversed(batch)


def label_suppresses(config: Config, repo: str, issue: dict, comment: dict) -> bool:
    labels = {label["name"] for label in issue["labels"] if label["name"].startswith(config.labels.prefix)}
    if config.labels.awaiting_user in {label["name"] for label in issue["labels"]}:
        return True
    if not labels:
        return False
    added = {}
    page = 1
    while True:
        events = gh_cached(f"repos/{repo}/issues/{issue['number']}/events?per_page=100&page={page}")
        for event in events:
            name = (event.get("label") or {}).get("name")
            if event["event"] == "labeled" and name in labels:
                added[name] = max(added.get(name, ""), event["created_at"])
        if len(events) < 100:
            break
        page += 1
    return any(added.get(name, "") > comment["created_at"] for name in labels)


def answered_by(body: str, role: str, config: Config) -> bool:
    who = signer(body, config)
    first = normalized(next((line for line in body.splitlines() if line.strip()), ""))
    first = re.sub(r"^[\s#*>]+", "", first)
    if who == config.roles.designer:
        for prefix in sorted(config.designer_signatures, key=len, reverse=True):
            if first.startswith(normalized(prefix)):
                return bool(role_variants(role, config) & role_variants(signature_name(prefix, config), config))
    elif role_variants(role, config) & role_variants(who, config):
        return True
    return named(first, role, config, signature=True)


def named_prs(waiting: str, repo: str, *, bare: bool = True) -> set[int]:
    """The PRs of this repository a wait field names, as `PR #N`, `PRN`, `PR owner/name#N`, or a /pull/ link."""
    numbers = set()
    for match in PR_NAMED.finditer(normalized(waiting)):
        owner, number, url_owner, url_number, unqualified = match.groups()
        if unqualified:
            if bare:
                numbers.add(int(unqualified))
        elif (owner or url_owner).lower() == repo.lower():
            numbers.add(int(number or url_number))
    return numbers


def _named_code_prs(waiting: str, config: Config) -> dict[tuple[str, int], Config]:
    """A bare PR number on a kitchen ticket refers only to the primary code repo."""
    refs = {}
    for index, view in enumerate(config.code_configs()):
        code = view.code_repo()
        for number in sorted(named_prs(waiting, code, bare=index == 0)):
            refs[code, number] = view
    return refs


def ticket_prs(config: Config, ticket: int, cache: dict) -> set[tuple[str, int]]:
    """The qualified PRs the ticket's `PR:` lines record, read once per cache."""
    key = ("links", ticket)
    if key not in cache:
        from dkitchen.outbound import PR_LINE
        kitchen = config.kitchen_repo()
        issue = issue_info(kitchen, ticket)
        texts = [issue.get("body") or "", *(comment["body"] or "" for comment in comments_backwards(kitchen, issue))]
        cache[key] = {(repo.lower(), int(number)) for text in texts for repo, number in PR_LINE.findall(text)}
    return cache[key]


def own_pr(pr: dict, ticket: int) -> bool:
    """Whether the PR is the ticket's own: its body cites `#ticket` or the ticket's link, or its branch holds
    `issue<ticket>`."""
    body = pr.get("body") or ""
    branch = (pr.get("head") or {}).get("ref") or ""
    return bool(re.search(rf"(?<![0-9A-Za-z])#{ticket}(?!\d)|/issues/{ticket}(?!\d)", body)
                or re.search(rf"issue-?{ticket}(?!\d)", branch, re.IGNORECASE))


def finished_prs(waiting: str, ticket: int, config: Config, repo: str,
                 cache: dict) -> tuple[set[str], str]:
    """For a wait naming PRs: the roles whose rows it no longer needs, and a note for the rows it keeps.

    When every PR named is merged or closed and is the ticket's own, the review and merge are over: the orchestrator,
    the verifier, and each PR's `review:<NAME>` reviewer are dropped. When a finished PR belongs to another ticket,
    the wait is a dependency that is now ready, so every row stays, noted with what happened to that PR."""
    refs = _named_code_prs(waiting, config)
    if not refs:
        return set(), ""
    missing = [ref for ref in refs if ref not in cache]
    if len(missing) > 1 and RECENT.get() is not None:
        shared = RECENT.get()
        to_fetch = {(code, n): f"repos/{code}/pulls/{n}" for code, n in missing
                    if ("gh", f"repos/{code}/pulls/{n}") not in shared}
        if len(to_fetch) > 1:
            def _fetch_pr(path: str) -> tuple[dict, bool]:
                try:
                    return gh(path), True
                except RuntimeError as error:
                    if isinstance(error, github.RateLimitError) or "404" not in str(error):
                        raise
                    return {"state": "open"}, False

            with ThreadPoolExecutor(max_workers=min(COMMENT_PREFETCH_WORKERS, len(to_fetch))) as pool:
                futures = [pool.submit(copy_context().run, _fetch_pr, path) for path in to_fetch.values()]
                for ref, future in zip(to_fetch, futures):
                    payload, ok = future.result()
                    cache[ref] = payload
                    if ok:
                        shared[("gh", to_fetch[ref])] = payload
    for code, number in refs:
        if (code, number) not in cache:
            try:
                cache[code, number] = gh_cached(f"repos/{code}/pulls/{number}")
            except RuntimeError as error:
                if isinstance(error, github.RateLimitError) or "404" not in str(error):
                    raise
                cache[code, number] = {"state": "open"}  # A missing PR cannot clear the wait.
    finished = {ref: cache[ref] for ref in refs if cache[ref].get("state") != "open"}

    def own(code: str, number: int) -> bool:
        if refs[code, number].split:
            return (code.lower(), number) in ticket_prs(config, ticket, cache)
        return own_pr(cache[code, number], ticket)

    if len(finished) == len(refs) and all(own(*ref) for ref in refs):
        roles = {config.roles.orchestrator, config.roles.verifier}
        for pr in finished.values():
            roles.update(label["name"][7:].strip() for label in pr.get("labels", [])
                         if label["name"].startswith("review:") and label["name"][7:].strip())
        return roles, ""
    qualify = len(config.code_repositories) > 1
    return set(), "; ".join(f"PR {code if qualify else ''}#{number} {'merged' if pr.get('merged_at') else 'closed'}"
                            for (code, number), pr in finished.items())


def _role_cleared(role: str, done: set[str], config: Config) -> bool:
    return any(role_variants(role, config) & role_variants(other, config) for other in done)


def _pr_wait_status(waiting_text: str, role: str, ticket: int, config: Config, repo: str,
                    cache: dict) -> tuple[bool, str]:
    """Whether `role`'s wait is cleared by finished own PRs, and any finished-PR note to keep.

    Semicolon-separated clauses are evaluated independently so a merged own PR in one clause clears
    its role without being blocked by an open PR in another clause."""
    clauses = [part.strip() for part in re.split(r"[;；]+", waiting_text) if part.strip()]
    if len(clauses) <= 1:
        done, note = finished_prs(waiting_text, ticket, config, repo, cache)
        return _role_cleared(role, done, config), note
    role_clauses = [part for part in clauses if named(part, role, config)]
    if not role_clauses:
        done, note = finished_prs(waiting_text, ticket, config, repo, cache)
        return _role_cleared(role, done, config), note
    notes: list[str] = []
    any_active = False
    for clause in role_clauses:
        if _named_code_prs(clause, config):
            done, note = finished_prs(clause, ticket, config, repo, cache)
            if _role_cleared(role, done, config):
                continue
            any_active = True
            if note:
                notes.append(note)
        else:
            done_all, note = finished_prs(waiting_text, ticket, config, repo, cache)
            if _role_cleared(role, done_all, config):
                continue
            any_active = True
            if note:
                notes.append(note)
    if not any_active:
        return True, ""
    return False, "; ".join(dict.fromkeys(notes))


def unanswered_waits(config: Config, repo: str, minutes: float, skip: set[int], *,
                     roles: list[str] | None = None, design_fallback: bool = False) -> list[dict]:
    names = role_names(config) if roles is None else roles
    moment = datetime.now(timezone.utc)
    found, prs = [], {}
    candidates = [issue for issue in open_issues(repo)
                  if "pull_request" not in issue and issue["number"] not in skip and issue["comments"]]
    _prefetch_comment_pages(repo, [(issue, (issue["comments"] + 99) // 100) for issue in candidates])
    for issue in candidates:
        answered, designer_seen = set(), []
        comments = comments_backwards(repo, issue)

        def cleared() -> bool:
            """Whether the ticket's latest designer comment clears it for closing; reads on past the executor comment
            the walk stopped at, within the page already fetched."""
            if not config.status.close_ok:
                return False
            if not designer_seen:
                designer_seen.extend(itertools.islice(
                    (c for c in comments if signer(c["body"], config) == config.roles.designer), 1))
            return bool(designer_seen) and clears_ticket(designer_seen[0]["body"], config)

        for comment in comments:
            who = signer(comment["body"], config)
            if who == config.roles.designer and not designer_seen:
                designer_seen.append(comment)
            if who != config.roles.executor:
                answered.update(name for name in names if answered_by(comment["body"], name, config))
                if design_fallback and who == config.roles.designer:
                    # Existing watch reminders accept a reply from any designer role.
                    answered.update(set(names) & set(designer_roles(config)))
                if len(answered) == len(names):
                    break
                continue
            if state_and_waiting(comment["body"], config)[0] == config.status.paused:
                break
            implicit = (design_request(comment["body"], config, issue.get("body") or "", cleared)
                        if design_fallback else [])
            elapsed = (moment - datetime.fromisoformat(comment["created_at"].replace("Z", "+00:00"))).total_seconds() / 60
            if elapsed > minutes:
                waiting = [name for name in names
                           if name not in answered and (waiting_for(comment["body"], name, config) or name in implicit)]
                waiting_text = state_and_waiting(comment["body"], config)[1] if waiting else ""
                for name in waiting:
                    cleared_role, note = _pr_wait_status(waiting_text, name, issue["number"], config, repo, prs)
                    if not cleared_role:
                        found.append({"ticket": issue["number"], "role": name, "minutes": elapsed,
                                      "summary": summary(comment["body"], config) + (f" ({note})" if note else ""),
                                      "url": comment["html_url"],
                                      "comment_id": comment["id"], "created_at": comment["created_at"]})
            break
    return sorted(found, key=lambda item: (item["created_at"], item["ticket"], item["role"]))


def pr_waits(config: Config, repo: str, skip: set[int]) -> list[dict]:
    """Open PRs of the code repo `repo` waiting on a review or a merge, judged by [merge] review_check.

    A shared code repo has none: its verdicts go on tickets and its team merges, so the tickets' own waits route it."""
    if config.shared or not config.merge.review_check:
        return []
    from dkitchen import orchestrate
    owner, name = repo.split("/", 1)
    query = """query($owner:String!, $name:String!, $endCursor:String) {
      rateLimit { limit remaining resetAt }
      repository(owner:$owner, name:$name) {
        defaultBranchRef { name }
        pullRequests(states:OPEN, first:100, after:$endCursor) {
          pageInfo { hasNextPage endCursor }
          nodes { number state isDraft baseRefName headRefOid updatedAt url
            labels(first:100) { nodes { name } pageInfo { hasNextPage } }
            commits(last:1) { nodes { commit { oid statusCheckRollup {
              contexts(first:100) { pageInfo { hasNextPage } nodes {
                ... on CheckRun { name status conclusion detailsUrl }
                ... on StatusContext { context state targetUrl }
              } }
            } } } }
          }
        }
      }
    }"""
    def fetch():
        return orchestrate.call(config, "gh", "api", "graphql", "--paginate", "--slurp",
                                "-f", f"query={query}", "-f", f"owner={owner}", "-f", f"name={name}")

    def validate(pages: list[dict]) -> None:
        for page in pages:
            for pr in page["data"]["repository"]["pullRequests"]["nodes"]:
                if pr["commits"]["nodes"][-1]["commit"]["oid"] != pr["headRefOid"]:
                    raise RuntimeError(f"PR #{pr['number']} HEAD moved during readiness query")
                if pr["labels"]["pageInfo"]["hasNextPage"]:
                    raise RuntimeError(f"PR #{pr['number']} has too many labels to route its review safely")

    pages = github.cached_graphql(f"pr-waits:{repo}", fetch, ttl=CACHE_TTL.get(), validate=validate)
    found = []
    for page in pages:
        repository = page["data"]["repository"]
        branch = repository["defaultBranchRef"]["name"]
        for pr in repository["pullRequests"]["nodes"]:
            if pr["number"] in skip:
                continue
            commit = pr["commits"]["nodes"][-1]["commit"]
            checks = {}
            rollup = commit["statusCheckRollup"]
            contexts = rollup["contexts"] if rollup else {"nodes": [], "pageInfo": {"hasNextPage": False}}
            if contexts["pageInfo"]["hasNextPage"]:
                checks = orchestrate.head_checks(config, repo, pr["headRefOid"])
            else:
                for check in contexts["nodes"]:
                    if "context" in check:
                        key, state, url = check["context"], check["state"].lower(), check["targetUrl"]
                    else:
                        key, url = check["name"], check["detailsUrl"]
                        state = (check["conclusion"] or "pending").lower() if check["status"] == "COMPLETED" else "pending"
                    checks.setdefault(key, []).append((state, url))
            result = orchestrate.readiness(config, repo, pr, branch, checks)
            if pr["isDraft"] and result["review"] != "failure":
                continue
            reviewers = [label["name"][7:].strip() for label in pr["labels"]["nodes"]
                         if label["name"].startswith("review:") and label["name"][7:].strip()]
            reviewer = reviewers[0] if reviewers else config.roles.verifier
            kind = "blocked"
            if result["ready"]:
                kind = "ready"
            elif result["review"] == "failure":
                kind = "review-failed"
            elif result["review"] in {"missing", "pending"}:
                kind = "review-missing"
            elapsed = (datetime.now(timezone.utc) - datetime.fromisoformat(pr["updatedAt"].replace("Z", "+00:00"))).total_seconds() / 60
            found.append({"ticket": pr["number"], "head": pr["headRefOid"], "kind": kind,
                          "role": reviewer if kind == "review-missing" else config.roles.orchestrator,
                          "minutes": elapsed, "created_at": pr["updatedAt"], "url": pr["url"],
                          "summary": kind + (": " + "; ".join(result["reasons"]) if result["reasons"] else ""),
                          "pending_only": result["pending_only"], "reasons": result["reasons"]})
    return found


def _code_pr_waits(config: Config, repo: str, skip: set[int]) -> Iterator[dict]:
    """Share ticket filters only with the kitchen itself. Qualify multi-repo PR rows and cursor keys."""
    views = config.code_configs()
    for view in views:
        code = view.code_repo() if len(views) > 1 else repo
        for item in pr_waits(view, code, set() if view.split else skip):
            yield {**item, "ref": f"{code}#{item['ticket']}"} if len(views) > 1 else item


def pr_wakes(config: Config, repo: str, role: str | None, reported: set[str], observed: dict,
             skip: set[int]) -> tuple[list[tuple[str, str, str]], dict]:
    found, pending = [], {}
    moment = now()
    target = role or config.roles.orchestrator
    orchestrator = bool(role_variants(target, config) & role_variants(config.roles.orchestrator, config))
    for item in _code_pr_waits(config, repo, skip):
        kind = item["kind"]
        key = f"{item.get('ref', item['ticket'])}:{item['head']}:{kind}"
        since = observed.get(key, moment)
        pending[key] = since
        ref = item.get("ref", "#" + str(item["ticket"]))
        line = f"PR {ref} {item['summary']}; waiting on {item['role']} {item['url']}"
        if (not (kind == "blocked" and item["pending_only"]) and key not in reported and
                role_variants(target, config) & role_variants(item["role"], config)):
            found.append((moment, line, key))
        elapsed = (datetime.fromisoformat(moment.replace("Z", "+00:00")) -
                   datetime.fromisoformat(since.replace("Z", "+00:00"))).total_seconds() / 60
        backstop = key + ":overdue"
        if (orchestrator and kind in {"ready", "review-missing", "blocked"} and config.watch.design_answer_minutes
                and elapsed > config.watch.design_answer_minutes and backstop not in reported):
            found.append((moment, line + f"; overdue for {elapsed:.0f} minutes", backstop))
    return found, pending


def unrouted_waits(config: Config, repo: str, checkout: Path, reported: set[int],
                   skip: set[int]) -> list[tuple[str, str, int]]:
    if not config.watch.unrouted_wait_minutes:
        return []
    cutoff = stamp(datetime.now(timezone.utc) - timedelta(minutes=config.watch.unrouted_wait_minutes))
    candidates = []
    issues = [issue for issue in open_issues(repo)
              if "pull_request" not in issue and issue["number"] not in skip and issue["comments"]]
    _prefetch_comment_pages(repo, [(issue, (issue["comments"] + 99) // 100) for issue in issues])
    for issue in issues:
        latest = None
        for comment in comments_backwards(repo, issue):
            latest = latest or comment
            if signer(comment["body"], config) != config.roles.executor:
                continue
            state, waiting = state_and_waiting(comment["body"], config)
            if (state == config.status.in_progress and waiting and not waiting.startswith(config.status.none)
                    and not any(named(waiting, name, config) for name in role_names(config))
                    and comment["id"] not in reported
                    and max(latest.get("updated_at", latest["created_at"]),
                            comment.get("updated_at", comment["created_at"])) < cutoff):
                candidates.append((issue, comment))
            break
    running = running_issues(checkout, config.sessions, repo) | tmux_issues(_tmux_panes(), config, repo) if candidates else set()
    return [(comment["created_at"], f"#{issue['number']} unrouted wait for over "
             f"{config.watch.unrouted_wait_minutes:g} minutes, with no running ding run or tmux job: "
             f"{summary(comment['body'], config)} {comment['html_url']}", comment["id"])
            for issue, comment in candidates if issue["number"] not in running]


def stalled(config: Config, repo: str, checkout: Path, hours: float, skip: set[int]) -> list[dict]:
    """Lines that name no wait yet have not moved for `hours`: open draft PRs not updated, and open tickets whose
    latest executor status is in progress with no wait, that nobody has updated since, and that have no running
    `ding run` or live tmux job (the same test as stale checks; a long job is quiet by design). Oldest first."""
    if not hours:
        return []
    moment = datetime.now(timezone.utc)
    cutoff = stamp(moment - timedelta(hours=hours))
    age = lambda updated: (moment - datetime.fromisoformat(updated.replace("Z", "+00:00"))).total_seconds() / 60
    found = []
    views = config.code_configs()
    for view in views:
        # In a separate code repo only drafts by the kitchen's account count.
        code, mine = view.code_repo(), viewer() if view.split else None
        pr_skip = set() if view.split else skip
        for page in itertools.count(1):
            batch = gh_cached(f"repos/{code}/pulls?state=open&sort=updated&direction=asc&per_page=100&page={page}")
            pulls = batch if mine is None else [pull for pull in batch if (pull.get("user") or {}).get("login") == mine]
            found += [{"ticket": pull["number"], "pr": True, "kind": "stalled", "role": config.roles.orchestrator,
                       "minutes": age(pull["updated_at"]), "created_at": pull["updated_at"], "url": pull["html_url"],
                       "summary": f"draft: {truncate(pull['title'], 120)}",
                       **({"ref": f"{code}#{pull['number']}"} if view.split or len(views) > 1 else {})}
                      for pull in pulls if pull["updated_at"] < cutoff and pull.get("draft") and pull["number"] not in pr_skip]
            if any(pull["updated_at"] >= cutoff for pull in batch) or len(batch) < 100:
                break
    done_hours = min(hours, DONE_STALLED_HOURS)
    done_cutoff = stamp(moment - timedelta(hours=done_hours))
    done_labels = {f"{config.labels.prefix}done", f"{config.labels.prefix}{config.status.done}"}
    candidates = [issue for issue in open_issues(repo)
                  if "pull_request" not in issue and issue["number"] not in skip
                  and issue["updated_at"] < done_cutoff
                  and not any(label["name"] == config.labels.awaiting_user for label in issue.get("labels", []))]
    running = running_issues(checkout, config.sessions, repo) | tmux_issues(_tmux_panes(), config, repo) if candidates else set()
    targets = [issue for issue in candidates if issue["number"] not in running]
    _prefetch_comment_pages(repo, [(issue, (issue["comments"] + 99) // 100) for issue in targets if issue.get("comments")])
    for issue in targets:
        has_done_label = any(label["name"] in done_labels for label in issue.get("labels", []))
        last = (next((comment for comment in comments_backwards(repo, issue)
                      if signer(comment["body"], config) == config.roles.executor), None)
                if issue.get("comments") else None)
        state, waiting = state_and_waiting(last["body"], config) if last is not None else ("", "")
        if (issue["updated_at"] < cutoff and last is not None
                and state == config.status.in_progress
                and (not waiting or waiting.startswith(config.status.none))):
            found.append({"ticket": issue["number"], "pr": False, "kind": "stalled",
                          "role": config.roles.orchestrator, "minutes": age(issue["updated_at"]),
                          "created_at": issue["updated_at"], "url": last["html_url"],
                          "summary": summary(last["body"], config)})
        elif has_done_label or state == config.status.done:
            text = f"done (unclosed): {summary(last['body'], config)}" if last is not None else "done (unclosed)"
            url = (last["html_url"] if last is not None
                   else issue.get("html_url") or f"https://github.com/{repo}/issues/{issue['number']}")
            found.append({"ticket": issue["number"], "pr": False, "kind": "stalled",
                          "role": config.roles.orchestrator, "minutes": age(issue["updated_at"]),
                          "created_at": issue["updated_at"], "url": url,
                          "summary": text})
    return sorted(found, key=lambda item: (item["created_at"], item["ticket"]))


def stalled_line(item: dict) -> str:
    return (f"{'PR ' if item['pr'] else ''}{item.get('ref', '#' + str(item['ticket']))} stalled, not updated for {item['minutes'] / 60:.0f} hours: "
            f"{item['summary']} {item['url']}")


def waits(args, config: Config) -> int:
    with poll_scope():
        names = role_names(config)
        if args.role is not None:
            names = [name for name in names if role_variants(name, config) & role_variants(args.role, config)]
        minutes = config.watch.design_answer_minutes if args.minutes is None else args.minutes
        skip = {config.log.issue} if config.log.issue else set()
        found = unanswered_waits(config, config.repository(), minutes, skip, roles=names) if names else []
        found += [item for item in _code_pr_waits(config, config.code_repo(), skip)
                  if item["minutes"] > minutes and (args.role is None or
                     role_variants(args.role, config) & role_variants(item["role"], config))]
        found.sort(key=lambda item: (item["created_at"], item["ticket"], item["role"]))
        quiet = (stalled(config, config.repository(), config.root, args.stalled_hours, skip)
                 if args.role is None or role_variants(args.role, config)
                 & role_variants(config.roles.orchestrator, config) else [])
        if args.json:
            print(json.dumps([{**item, "station": item["role"]} for item in found + quiet], ensure_ascii=False))
        else:
            for item in found:
                ref = item.get("ref", "#" + str(item["ticket"]))
                print(f"{'PR ' if 'head' in item else ''}{ref} waiting on {item['role']} for {item['minutes']:.0f} minutes: "
                      f"{item['summary']} {item['url']}")
            if quiet:
                print("stalled:")
                for item in quiet:
                    print(stalled_line(item))
        if budget := github.format_rate_limit_summary():
            print(budget, file=sys.stderr)
        return 0


def unanswered_design(config: Config, repo: str, reported: set[int], skip: set[int]) -> list[tuple[str, str, int]]:
    if config.watch.design_answer_minutes == 0:
        return []
    designers = designer_roles(config)
    found = {}
    for item in unanswered_waits(config, repo, config.watch.design_answer_minutes, skip,
                                 roles=[*designers, config.roles.verifier], design_fallback=True):
        if item["comment_id"] not in reported:
            found.setdefault(item["comment_id"], (item, []))[1].append(item["role"])
    return [(item["created_at"], f"#{item['ticket']} waiting on {', '.join(names)} for {item['minutes']:.0f} minutes "
             f"with no {'designer' if all(name in designers for name in names) else 'role'} reply: "
             f"{item['summary']} {item['url']}", item["comment_id"]) for item, names in found.values()]


def stale(config: Config, repo: str, checkout: Path, hours: float, reported: set[int],
          skip: set[int]) -> list[tuple[str, str, int]]:
    """(time, line, comment id) for in-progress tickets whose executor has gone quiet."""
    cutoff = stamp(datetime.now(timezone.utc) - timedelta(hours=hours))
    candidates = [issue for issue in open_issues(repo)
                  if "pull_request" not in issue and issue["number"] not in skip and issue["comments"]
                  and issue["updated_at"] < cutoff
                  and not any(label["name"] == config.labels.awaiting_user for label in issue["labels"])]
    running = running_issues(checkout, config.sessions, repo) | tmux_issues(_tmux_panes(), config, repo) if candidates else set()
    targets = [issue for issue in candidates if issue["number"] not in running]
    _prefetch_comment_pages(repo, [(issue, (issue["comments"] + 99) // 100) for issue in targets])
    found = []
    for issue in targets:
        last = next(comments_backwards(repo, issue), None)
        if (last is not None and last["id"] not in reported
                and signer(last["body"], config) == config.roles.executor
                and state_and_waiting(last["body"], config)[0] == config.status.in_progress
                and not label_suppresses(config, repo, issue, last)):
            found.append((last["created_at"], f"#{issue['number']} executor silent for over {hours:g} hours, with no "
                                              f"running ding run or tmux job: {summary(last['body'], config)} "
                                              f"{last['html_url']}", last["id"]))
    return found


def idle(config: Config, repo: str, checkout: Path, observed: dict, reported: set[int],
         skip: set[int]) -> tuple[list[tuple[str, str, int]], dict]:
    """Idle in-progress executors, and first-observation times when board has no session update time."""
    if config.watch.idle_minutes == 0:
        return [], {}
    issues = [issue for issue in open_issues(repo)
              if "pull_request" not in issue and issue["number"] not in skip and issue["comments"]
              and not any(label["name"] == config.labels.awaiting_user for label in issue["labels"])]
    if not issues:
        return [], {}
    output = _board_output(checkout)
    sessions = {}
    for line in output.splitlines()[1:]:
        if not line.strip():
            break
        cells = line.split("\t")
        if len(cells) >= 6:
            for number in board_tickets(cells, config.sessions, repo):
                sessions.setdefault(number, []).append(cells[2])
    running = board_running(output, config.sessions, repo) | tmux_issues(_tmux_panes(), config, repo)
    targets = [issue for issue in issues
               if not (issue["number"] in running or not sessions.get(issue["number"])
                       or any(status not in {"idle", "notLoaded"} for status in sessions[issue["number"]]))]
    _prefetch_comment_pages(repo, [(issue, (issue["comments"] + 99) // 100) for issue in targets])
    moment = datetime.now(timezone.utc)
    found, pending = [], {}
    for issue in targets:
        number = issue["number"]
        last = next((comment for comment in comments_backwards(repo, issue)
                     if signer(comment["body"], config) == config.roles.executor), None)
        if (last is None or last["id"] in reported
                or state_and_waiting(last["body"], config)[0] != config.status.in_progress
                or label_suppresses(config, repo, issue, last)):
            continue
        previous = observed.get(str(number), {})
        since = previous.get("since") if previous.get("comment_id") == last["id"] else None
        # Board exposes no session update time; persist when all idle conditions were first observed.
        since = since or stamp(moment)
        pending[str(number)] = {"comment_id": last["id"], "since": since}
        began = max(datetime.fromisoformat(since.replace("Z", "+00:00")),
                    datetime.fromisoformat(last.get("updated_at", last["created_at"]).replace("Z", "+00:00")))
        minutes = (moment - began).total_seconds() / 60
        if minutes > config.watch.idle_minutes:
            found.append((stamp(moment), f"#{number} executor idle for {minutes:.0f} minutes while still in progress, "
                                        f"with no running ding run or tmux job: {summary(last['body'], config)} "
                                        f"{last['html_url']}", last["id"]))
    return found, pending


def missing_waiters(config: Config, repo: str, reported: set[int], skip: set[int]) -> list[tuple[str, str, int]]:
    """In-progress tickets whose latest owner is a Claude Code session that has kept no inbox waiter for a while.

    Without a waiter, ding messages wait unread and task-exit wakes reach no one. Only sessions that claimed a ticket
    on this host are checked, through the ticket `ding claim` recorded; the watch cannot see waiters elsewhere.
    """
    if not config.watch.executor_listener_minutes:
        return []
    from dkitchen.ding import owner_references
    moment = time.time_ns()
    candidates = []
    for entry in inbox.sessions():
        minutes = inbox.silent_minutes(entry, moment)
        ticket = re.fullmatch(r"(.+)#([1-9][0-9]*)", entry.get("ticket") or "")
        if (minutes is None or not config.watch.executor_listener_minutes < minutes <= WAITER_LOOKBACK_DAYS * 1440
                or not ticket or ticket[1].lower() != repo.lower() or int(ticket[2]) in skip):
            continue
        candidates.append((entry, minutes, int(ticket[2])))
    found = []
    for entry, minutes, number in candidates:
        kind = entry.get("kind") if entry.get("kind") in inbox.PREFIXES else "claude"
        label = inbox.label(kind)
        try:
            issue = open_issue(repo, number)
            if (issue is None or "pull_request" in issue or not issue["comments"]
                    or any(label["name"] == config.labels.awaiting_user for label in issue["labels"])):
                continue
            last, owner = None, None
            for comment in comments_backwards(repo, issue):
                if last is None and signer(comment["body"], config) == config.roles.executor:
                    last = comment
                owner = owner or next(reversed(owner_references(comment["body"])), None)
                if last is not None and owner is not None:
                    break
        except github.RateLimitError:
            raise
        except (RuntimeError, ValueError, KeyError, subprocess.TimeoutExpired) as error:
            # One unreadable ticket in an old record must not stop the watch.
            poll_warning(f"ding: could not check #{number} for {label} session {entry['id']}: {error}",
                         f"ding: could not check #{number}")
            continue
        owner = owner or next(reversed(owner_references(issue.get("body"))), None)
        if (last is None or owner != inbox.target(entry["id"], kind) or last["id"] in reported
                or state_and_waiting(last["body"], config)[0] != config.status.in_progress
                or label_suppresses(config, repo, issue, last)):
            continue
        line = (f"#{issue['number']} {label} executor {entry['id']} has run no `ding inbox --wait` for "
                f"{minutes:.0f} minutes while in progress, so ding messages and task-exit wakes cannot reach it "
                f"until it starts one: {summary(last['body'], config)} {last['html_url']}")
        found.append((now(), line, last["id"]))
    return found


CLOSED_AS = {"not_planned": "was closed as not planned", "duplicate": "was closed as a duplicate"}


def finished_tickets(config: Config, repo: str, since: str,
                     skip: set[int]) -> dict[int, tuple[str, str, set[str], str]]:
    """Tickets that got an executor `done` status or were closed since `since`:
    number -> (time, link, trigger ids, "just finished" or how it was closed).

    Reads the comment and event listings the poll's `collect` already fetched."""
    found: dict[int, tuple[str, str, set[str], str]] = {}

    def add(number: int, moment: str, url: str, trigger: str, how: str = "just finished"):
        old = found.get(number, (moment, url, set(), how))
        found[number] = (min(old[0], moment), old[1], old[2] | {trigger},
                         "just finished" if "just finished" in (old[3], how) else how)

    for comment in recent_comments(repo, since):
        number, body = issue_number(comment["issue_url"]), comment["body"]
        if (number not in skip and signer(body, config) == config.roles.executor
                and state_and_waiting(body, config)[0] == config.status.done):
            add(number, comment["updated_at"], comment["html_url"], f"comment {comment['id']}")
    for event in recent_events(repo, since):
        issue = event.get("issue") or {}
        if event["event"] == "closed" and "pull_request" not in issue and issue.get("number") not in skip:
            reason = event.get("state_reason") or issue.get("state_reason")
            add(issue["number"], event["created_at"], issue["html_url"], f"event {event['id']}",
                CLOSED_AS.get(reason, "just finished"))
    return found


def waiting_tickets(waiting: str) -> set[int]:
    """The tickets a Waiting on field names as `#N`; a PR (`PR #N`, a pull URL) or another repo's `repo#N` is not one."""
    return {int(number) for number in TICKET_NAMED.findall(PR_NAMED.sub(" ", waiting))}


def waiters(config: Config, repo: str, targets: set[int], skip: set[int]) -> list[tuple[int, int]]:
    """(waiting ticket, awaited ticket) for open tickets whose latest executor status waits on one of `targets`."""
    found = []
    candidates = [issue for issue in open_issues(repo)
                  if "pull_request" not in issue and issue["number"] not in skip and issue["comments"]]
    _prefetch_comment_pages(repo, [(issue, (issue["comments"] + 99) // 100) for issue in candidates])
    for issue in candidates:
        last = next((comment for comment in comments_backwards(repo, issue)
                     if signer(comment["body"], config) == config.roles.executor), None)
        if last is None:
            continue
        state, waiting = state_and_waiting(last["body"], config)
        if state in {config.status.paused, config.status.done} or waiting.startswith(config.status.none):
            continue
        found += [(issue["number"], number) for number in sorted(waiting_tickets(waiting) & targets - {issue["number"]})]
    return found


def finished_waits(config: Config, repo: str, since: str, reported: set[str], checked: set[str],
                   skip: set[int]) -> list[tuple[str, str, str]]:
    """(time, line, "M>N") for each open ticket M whose latest executor status waits on #N, once #N is done or closed.

    The open tickets are read only for a finished ticket not yet in `checked`; one that no one waited on is added
    to `checked`, so the open tickets are not read again for it. A pair in `reported` is not found again."""
    finished = {number: item for number, item in finished_tickets(config, repo, since, skip).items()
                if not item[2] <= checked}
    if not finished:
        return []
    found = [(finished[number][0],
              f"#{waiting} is waiting on #{number}, which {finished[number][3]} {finished[number][1]}",
              f"{waiting}>{number}")
             for waiting, number in waiters(config, repo, set(finished), skip) if f"{waiting}>{number}" not in reported]
    named = {int(key.split(">")[1]) for _, _, key in found}
    for number, (_, _, triggers, _) in finished.items():
        if number not in named:
            checked |= triggers
    return found


def closable_tickets(config: Config, repo: str, since: str, reported: set[str], checked: set[str],
                     skip: set[int]) -> list[tuple[str, str, str]]:
    """(time, line, comment id) for each open ticket whose latest designer comment holds `[status] close_ok`, once.

    Reads the comment listing the poll's `collect` already fetched, so a poll with no such comment costs no GitHub
    call. The ticket's state is read only for a comment not yet in `reported` or `checked`; a comment on a closed
    ticket or a PR is added to `checked`, so it is not read again."""
    if not config.status.close_ok:
        return []
    latest = {}
    for comment in recent_comments(repo, since):
        number = issue_number(comment["issue_url"])
        if (number not in skip and signer(comment["body"], config) == config.roles.designer
                and (number not in latest or comment["created_at"] >= latest[number]["created_at"])):
            latest[number] = comment
    found = []
    for number, comment in sorted(latest.items()):
        key = str(comment["id"])
        if key in reported or key in checked or not clears_ticket(comment["body"], config):
            continue
        issue = issue_info(repo, number)
        if issue.get("state") != "open" or "pull_request" in issue:
            checked.add(key)
            continue
        found.append((comment["updated_at"], f"#{number} is ready to close: the designer wrote "
                      f"{config.status.close_ok!r} {comment['html_url']}", key))
    return found


def job_label(run: dict) -> str:
    return f"{Path(run['progress']).parent.name}/{Path(run['progress']).name}" if "progress" in run else f"run {run['run_id'][:8]}"


def job_tickets(runs: list[dict], repo: str) -> dict[str, str]:
    """Ticket text for each run's thread, from the registry's launching session and the tickets it owns, as
    `tmux_issues` ties them. One GitHub read, made only when a job is being reported. A failed read returns {}, so
    the caller reports nothing this poll and retries on the next."""
    try:
        owned = _issue_map(repo, raise_errors=True)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.TimeoutExpired) as exc:
        summary = "ding: job ticket lookup failed; reporting jobs on the next poll"
        poll_warning(f"{summary}: {' '.join(str(exc).split())}", summary)
        return {}
    return {run["run_id"]: ", ".join(f"#{number}" for number in sorted(owned.get(run["thread_id"], set())))
            or "no ticket found" for run in runs}


def progress_finished(run: dict) -> bool:
    """True when the run's progress file is readable and no longer says `running`, a cheap skip before `os.kill`."""
    if "progress" not in run:
        return False
    try:
        data = json.loads(Path(run["progress"]).read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return False
    return isinstance(data, dict) and data.get("state") not in (None, "running")


def _wake_alerts(repo: str) -> Path:
    from dkitchen.config import state_root
    return state_root() / "orca" / "wake-alerts" / quote(repo.lower(), safe="")


def record_wake_alert(repo: str, ticket: int, run_id: str, exit_code: int, *, reason: str = "probe_exhausted") -> None:
    """Index only failed wake checks. An orchestrator may start after the exit or work in another checkout."""
    from dkitchen import ding
    ding.save_dispatch(_wake_alerts(repo) / f"{run_id}.json", {"ticket": ticket, "exit_code": exit_code, "reason": reason})


def pending_wake_alerts(repo: str, reported: set[str], skip: set[int]) -> dict[str, str]:
    from dkitchen import orca
    pending = {}
    for entry in sorted(_wake_alerts(repo).glob("*.json")):
        run = entry.stem
        if run in reported or not orca._request_id(run):
            continue
        try:
            data = json.loads(entry.read_bytes(), object_pairs_hook=orca._unique_fields)
            number, code = data["ticket"], data["exit_code"]
            reason = data.get("reason", "probe_exhausted")
            if type(number) is not int or number <= 0 or type(code) is not int or reason not in orca.WAKE_ALERTS:
                raise ValueError("Invalid job alert")
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            poll_warning(f"Cannot read Orca wake alert {entry}", "Cannot read an Orca wake alert")
            continue
        if number not in skip:
            detail = ("because the Orca runtime changed" if reason == "runtime_changed"
                      else "after three identity check retries")
            pending[run] = (f"#{number} Orca job {run} (exit {code}) could not wake the Worker {detail}. "
                            f"Check ding status --issue {number} and the job record "
                            "before contacting the Worker. Do not rerun the job to resend the wake.")
    return pending


def live_runs(runs: list[dict], config: Config) -> list[dict]:
    """The runs still running that this kitchen started; another project's job on the same host is not its own."""
    from dkitchen import ding
    alive = []
    for run in runs:
        try:
            os.kill(run["pid"], 0)
        except ProcessLookupError:
            continue
        except PermissionError:
            pass
        if not own_run(run, config):
            continue
        if ding.run_state(run) == "running":
            alive.append(run)
    return alive


def stalled_jobs(config: Config, repo: str, runs: list[dict], reported: set[str], moment: float) -> list[tuple[str, str, str]]:
    """(time, line, "run_id@updated") for each running `ding launch --progress` job whose progress file, still
    `running`, has not changed for [watch] stale_minutes (and for the board's STALE time). The key holds the file's
    update time, so a job that moves and stalls again is a new stall. Reads local files only; GitHub is read only
    to name the ticket of a job being reported."""
    from dkitchen import ding
    if config.watch.stale_minutes == 0:
        return []
    limit = max(config.watch.stale_minutes * 60, ding.STALE_PROGRESS)
    found = []
    for run in runs:
        if "progress" not in run:
            continue
        try:
            data = json.loads(Path(run["progress"]).read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeError):
            continue
        if not isinstance(data, dict) or data.get("state") != "running":
            continue
        age = ding.progress_age(data, moment)
        if age is None:
            try:
                mtime = Path(run["progress"]).stat().st_mtime
            except OSError:
                continue
            age, stamped = moment - mtime, f"mtime:{int(mtime)}"
        else:
            stamped = data["updated"]["utc"]
        key = f"{run['run_id']}@{stamped}"
        if age <= limit or key in reported:
            continue
        found.append((run, key, age, ding.progress_summary(run["progress"], moment)))
    live = {run["run_id"] for run in live_runs([item[0] for item in found], config)}
    found = [item for item in found if item[0]["run_id"] in live]
    tickets = job_tickets([item[0] for item in found], repo) if found else {}
    found = [item for item in found if item[0]["run_id"] in tickets]
    return [(stamp(datetime.fromtimestamp(moment, timezone.utc)),
             f"{tickets[run['run_id']]}: job {job_label(run)} has made no progress for {int(age // 60)} minutes "
             f"(threshold {config.watch.stale_minutes:g}): {summary}", key)
            for run, key, age, summary in found]


def overrun_jobs(config: Config, repo: str, runs: list[dict], reported: set[str], moment: float) -> list[tuple[str, str, str]]:
    """(time, line, run_id) for each running `ding launch --expect-hours H` job that has run past
    [watch] overrun_factor x H, once. Reads local files only; GitHub is read only to name the ticket."""
    from dkitchen import ding
    if config.watch.overrun_factor == 0:
        return []
    found = []
    for run in runs:
        if "expect_hours" not in run or run["run_id"] in reported or progress_finished(run):
            continue
        hours = moment / 3600 - run["started_ns"] / 3.6e12
        if hours > config.watch.overrun_factor * run["expect_hours"]:
            found.append((run, hours))
    live = {run["run_id"] for run in live_runs([item[0] for item in found], config)}
    found = [item for item in found if item[0]["run_id"] in live]
    tickets = job_tickets([item[0] for item in found], repo) if found else {}
    found = [item for item in found if item[0]["run_id"] in tickets]
    return [(stamp(datetime.fromtimestamp(moment, timezone.utc)),
             f"{tickets[run['run_id']]}: job {job_label(run)} has run {hours:.1f} hours against its estimate of "
             f"{run['expect_hours']:g} (threshold {config.watch.overrun_factor:g}x); last progress: "
             f"{ding.progress_summary(run['progress'], moment) if 'progress' in run else 'none'}", run["run_id"])
            for run, hours in found]


def stalled_wakes(config: Config, repo: str, checkout: Path, hours: float, reported: dict[str, str],
                  skip: set[int]) -> tuple[list[tuple[str, str, str]], set[str]]:
    """Stalled items not reported in the last STALLED_EVERY_HOURS, and the keys of every item stalled now."""
    cutoff = stamp(datetime.now(timezone.utc) - timedelta(hours=STALLED_EVERY_HOURS))
    found, current = [], set()
    for item in stalled(config, repo, checkout, hours, skip):
        key = f"{'PR ' if item['pr'] else ''}{item.get('ref', '#' + str(item['ticket']))}"
        current.add(key)
        if reported.get(key, "") < cutoff:
            found.append((item["created_at"], stalled_line(item), key))
    return found, current


def command_output(run: str, checkout: Path) -> str:
    """The stripped stdout of a [watch] commands entry run from the checkout; RuntimeError says why it failed."""
    try:
        done = subprocess.run(shlex.split(run), cwd=checkout, capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=COMMAND_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"timed out after {COMMAND_TIMEOUT}s") from None
    except OSError as error:
        raise RuntimeError(str(error)) from None
    if done.returncode:
        lines = done.stderr.strip().splitlines()
        raise RuntimeError(f"exit {done.returncode}" + (f": {lines[-1]}" if lines else ""))
    return done.stdout.strip()


def command_wakes(commands: list, checkout: Path, last: dict[str, str], due: dict[str, float],
                  failed: set[str]) -> tuple[list[tuple[str, str, str]], dict[str, str]]:
    """Outputs of the commands now due that differ from the last run, and the last output of every command."""
    found, pending = [], {command.run: last[command.run] for command in commands if command.run in last}
    for command in commands:
        if time.monotonic() < due.get(command.run, 0):
            continue
        due[command.run] = time.monotonic() + command.every_minutes * 60
        try:
            output = command_output(command.run, checkout)
        except RuntimeError as error:
            if command.run not in failed:
                failed.add(command.run)
                retry = f"retrying every {command.every_minutes:g} minutes"
                poll_warning(f"{now()} watch command {command.run!r} failed: {error}; {retry}",
                             f"ding: watch command failed; {retry}")
            continue
        failed.discard(command.run)
        if output and output != pending.get(command.run):
            found.append((now(), output, command.run))
        pending[command.run] = output
    return found, pending


def _cursor_paths(repo: str, role: str | None) -> tuple[Path, Path]:
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    suffix = ".for-" + quote(role, safe="") if role is not None else ""
    path = state / "ding/watch" / f"{repo.replace('/', '-')}{suffix}.json"
    return path, path.parent / "scoped" / quote(repo, safe="") / path.name


def default_state(repo: str, role: str | None = None) -> Path:
    # OWNER-REPO is ambiguous when either part contains a hyphen.
    path, scoped = _cursor_paths(repo, role)
    if path.exists() and json.loads(path.read_text()).get("watch_repo", repo) != repo:
        return scoped
    if scoped.exists():
        if path.exists():
            raise ValueError(f"Multiple legacy watch cursors for {repo}. Reconcile them before starting the watch")
        return scoped
    return path


ROLE_MOVED = 79  # Private watch worker exit, distinct from lock and stdout errors.


def role_state(config: Config, repo: str, role: str | None) -> Path:
    if role is None or role == config.roles.orchestrator:
        return default_state(repo)
    # An alias and the canonical spelling can collide with different kitchens.
    variants = role_variants(role, config)
    prefix = repo.replace("/", "-") + ".for-"
    existing = []
    for path in _cursor_paths(repo, role):
        for candidate in path.parent.glob(f"{prefix}*.json"):
            alias = unquote(candidate.stem[len(prefix):])
            if normalized(alias) in variants and json.loads(candidate.read_text()).get("watch_repo", repo) == repo:
                existing.append(candidate)
    if len(existing) > 1:
        raise ValueError(f"Multiple legacy watch cursors for {role}. Reconcile them before starting the watch")
    return existing[0] if existing else default_state(repo, role)


def target(args, config: Config, repo: str) -> tuple[str | None, Path]:
    from dkitchen import roles

    role = getattr(args, "role", None)
    if role:
        role = roles.canonical(role, config) or role
    if role == config.roles.orchestrator:
        role = None
    return role, args.state or role_state(config, repo, role)


def holder_check(config: Config, repo: str, watched: str | None):
    """A check that returns why the calling session must not watch this role, or None; warns once when it can't tell.

    A watch belongs to the session that took the role with `ding role take`. Nothing is checked for a NAME that is
    not a standing role (the orchestrator, a designer line, or the verifier).
    """
    from dkitchen import roles
    role = roles.canonical(watched if watched is not None else config.roles.orchestrator, config)
    caller = inbox.current_session()
    if role is None:
        return lambda: None
    if caller is None:
        def bot_taken() -> str | None:
            if (roles.holder(role, repo) or {}).get("kind") == "orca-bot":
                return f"{role} is an Orca Bot role. Use ding watch --via orca-bot"
            return None

        print(f"ding: no Claude Code, Antigravity (agy), or Codex session id here, so the native holder of {role} is not checked",
              file=sys.stderr)
        return bot_taken
    warned = False
    generation = None

    def moved() -> str | None:
        nonlocal warned, generation
        record = roles.holder(role, repo)
        if record is None:
            if not warned:
                print(f"ding: nobody has taken {role}; its session runs `ding role take {role}`", file=sys.stderr)
                warned = True
            return None
        if (record.get("kind"), record["id"]) == caller:
            if generation is None:
                generation = record.get("generation", 0)
            elif generation != record.get("generation", 0):
                return f"role {role} changed hands since this watch started"
            return None
        return f"role {role} is held by {record['id']} since {record.get('taken_at')}"
    return moved


def unread_roles(config: Config, repo: str, reported: set[str]) -> list[tuple[str, str, str]]:
    """Other standing roles on Claude Code or agy whose inbox holds a message no watch or waiter has read in time.

    A standing role reads its inbox through its watch; when the watch is gone, `ding send --role` still queues the
    message and exits 3, and only this check tells anyone. Keyed by the oldest unread message, so each is told once.
    """
    if not config.watch.executor_listener_minutes:
        return []
    from dkitchen import roles
    caller = inbox.current_session()
    moment = time.time_ns()
    found = []
    for role, record in roles.holders(repo).items():
        kind, session_id = record.get("kind"), record.get("id")
        if kind not in inbox.PREFIXES or not isinstance(session_id, str) or (kind, session_id) == caller:
            continue
        try:
            if inbox.listener(session_id) is not None:
                continue
            messages = [m for m in inbox.pending(session_id) if inbox.for_role(m, repo, role, legacy=True)]
        except (OSError, ValueError):
            continue
        if not messages or messages[0].get("id") in reported:
            continue
        minutes = (moment - messages[0].get("time_ns", moment)) / 60e9
        if minutes <= config.watch.executor_listener_minutes:
            continue
        line = (f"{role} ({inbox.target(session_id, kind)}) has {len(messages)} unread ding message(s), the oldest "
                f"from {messages[0].get('sender') or 'an unnamed sender'} {minutes:.0f} minutes ago, and no watch "
                "reads its inbox: ask the user to restart that role's watch, or to hand the role over with "
                "/shift-change")
        found.append((now(), line, messages[0]["id"]))
    return found


def own_inbox(stack: ExitStack) -> tuple[str, Callable[[], list[dict]]] | None:
    """The calling Claude Code or agy session's inbox, held by the watch while it runs; None for Codex, outside a
    session, or when a separate `ding inbox --wait` already reads it."""
    caller = inbox.current_session()
    if caller is None or caller[0] not in inbox.PREFIXES:
        return None
    kind, session_id = caller
    check = stack.enter_context(inbox.listening(session_id, kind=kind))
    if check is None:
        print("ding: another `ding inbox --wait` reads this session's inbox, so this watch leaves messages to it",
              file=sys.stderr)
        return None
    return session_id, check


def _replace(path: Path, value: dict, *, durable: bool = False) -> None:
    from dkitchen import ding

    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as out:
        tmp = Path(out.name)
        try:
            json.dump(value, out, ensure_ascii=False)
            out.flush()
            if durable:
                os.fsync(out.fileno())
            tmp.replace(path)
            if durable:
                ding._fsync_directory(path.parent)
        finally:
            tmp.unlink(missing_ok=True)


def _publish_pending(path: Path, state: dict, repo: str, role: str, generation: int) -> None:
    from dkitchen import orca

    pending = state.get("bot_pending")
    if not pending:
        return
    if (pending["repo"], pending["role"], pending["generation"]) != (repo, role, generation):
        raise ValueError("Pending watch batch belongs to another kitchen or assignment")
    orca.enqueue({**pending, "client_message_id": pending["id"], "message": pending["text"]})
    del state["bot_pending"]
    _replace(path, state, durable=True)


def recover_bot_mail(config: Config, repo: str, role: str, generation: int) -> None:
    """Finish a cursor commit under the role lock before the previous Bot loses the role."""
    path = role_state(config, repo, role)
    if path.exists():
        _publish_pending(path, json.loads(path.read_text()), repo, role, generation)


def _health_path(repo: str, role: str) -> Path:
    from dkitchen.config import state_root

    key = hashlib.sha256(f"{repo}\0{role}".encode()).hexdigest()
    return state_root() / "orca/watch" / f"{key}.json"


def bot_health(repo: str, role: str, generation: int) -> dict:
    path = _health_path(repo, role)
    try:
        status = json.loads(path.read_text())
        if status["generation"] != generation:
            return {"state": "stopped"}
        if not isinstance(status["state"], str) or not isinstance(status["heartbeat_ns"], int):
            raise TypeError("Invalid Bot watch health record")
        with path.with_suffix(".lock").open("r") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                if time.time_ns() - status["heartbeat_ns"] > 60 * 10**9:
                    status["state"] = "stale"
                elif _stop_requested(path, status["run_id"]):
                    status["state"] = "stopping"
            else:
                status["state"] = "stopped"
        return status
    except FileNotFoundError:
        return {"state": "stopped"}
    except (KeyError, TypeError) as exc:
        raise ValueError("Invalid Bot watch health record") from exc


def _stop_requested(path: Path, run_id: str) -> bool:
    try:
        return json.loads(path.with_suffix(".stop").read_text())["run_id"] == run_id
    except FileNotFoundError:
        return False
    except (KeyError, TypeError) as exc:
        raise ValueError("Invalid Bot watch stop record") from exc


class BotWatch:
    def __init__(self, owner, *, until_ready: bool = False):
        self.owner = owner
        self.until_ready = until_ready
        self.path = _health_path(owner.repo, owner.role)
        self.status = {"run_id": str(uuid4()), "pid": os.getpid(), "generation": owner.generation,
                       "state": "starting", "last_error": None, "heartbeat_ns": 0}

    def update(self, state: str, error: str | None = None) -> None:
        self.status.update(state=state, last_error=error, heartbeat_ns=time.time_ns())
        _replace(self.path, self.status)

    def moved(self) -> str | None:
        try:
            self.owner.validate()
        except ValueError:
            return f"{self.owner.role} changed hands"
        if _stop_requested(self.path, self.status["run_id"]):
            return "stop requested"
        if time.time_ns() - self.status["heartbeat_ns"] >= 10 * 10**9:
            self.update(self.status["state"], self.status["last_error"])
        return None

    def notify_ready(self) -> bool:
        from dkitchen import ding, orca, roles

        if not self.until_ready or not orca.has_mail(self.owner.repo, self.owner.role):
            return False
        # Serialize the final check with handoff, stop and claim. An idle watch never takes this lock.
        with self.owner.guard_home(), ding.writer(roles.registry(self.owner.repo), blocking=True):
            if self.moved() or not orca.has_mail(self.owner.repo, self.owner.role):
                return False
            print("ORCA_INBOX_READY", flush=True)
            return True

    def commit(self, path: Path, state: dict, lines: list[str]) -> None:
        if lines:
            state["bot_pending"] = {**self.owner.route, "id": str(uuid4()), "time_ns": time.time_ns(),
                                    "sender": "ding watch", "text": "\n".join(lines)}
        _replace(path, state, durable=True)
        _publish_pending(path, state, **self.owner.route)

    def start_background(self, options: list[str]) -> int:
        log = self.path.with_suffix(".log")
        command = [sys.executable, "-m", "dkitchen.ding", "watch", *options, "--bot-worker", self.owner.thread_id]
        with os.fdopen(os.open(log, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600), "a") as out:
            child = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=out, stderr=out, start_new_session=True)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and child.poll() is None:
            health = bot_health(**self.owner.route)
            if health.get("pid") == child.pid and health["state"] in ("running", "error"):
                print(f"Watching {self.owner.role} (pid {child.pid}). Log: {log}")
                return 0
            time.sleep(0.05)
        raise ValueError(f"Could not confirm watch startup. Check {log} and ding status --role {self.owner.role}")


def home_watch(args) -> int:
    from dkitchen import orca, roles

    home = roles.bot_home(orca.current())
    args.until_ready = True
    args.generation = home.owner.generation
    cwd = os.open(".", os.O_RDONLY)
    try:
        os.chdir(home.config.root)
        return bot_watch(args, home.config, [], owner=home.owner)
    finally:
        try:
            os.fchdir(cwd)
        finally:
            os.close(cwd)


def bot_watch(args, config: Config, options: list[str], *, owner=None) -> int:
    from dkitchen import ding, orca, roles

    if args.until_ready != (args.generation is not None):
        raise ValueError("Use --until-ready and --generation together")
    if args.until_ready and (args.background or args.stop or args.bot_worker is not None):
        raise ValueError("--until-ready runs in the Bot's owner Home Chat without --background, --stop or --bot-worker")
    if args.state or args.socket or args.watch_worker or (args.stop and args.background):
        raise ValueError("Bot watches use the role's default cursor and no Codex socket. Choose --stop or --background")
    if not math.isfinite(args.interval) or args.interval <= 0 or not math.isfinite(args.settle) or args.settle < 0:
        raise ValueError("Use a positive poll interval and a nonnegative settle time")
    if owner is None:
        owner = roles.assignment(args.role or config.roles.orchestrator, config)
    roles.bot_owner(owner, args.generation)
    if args.until_ready:
        orca.verify_current(owner.binding)
    if args.bot_worker and args.bot_worker != owner.thread_id:
        raise ValueError("Bot assignment changed before watch startup")
    args.role = owner.role
    bot = BotWatch(owner, until_ready=args.until_ready)
    if args.stop:
        with owner.locked():
            health = bot_health(**owner.route)
            if health["state"] != "stopped":
                _replace(bot.path.with_suffix(".stop"), {"run_id": health["run_id"]})
                print(f"Stop requested for {owner.role}")
            else:
                print(f"{owner.role} watch already stopped")
        return 0
    bot.path.parent.mkdir(mode=0o700, exist_ok=True, parents=True)
    if args.background and not args.bot_worker:
        return bot.start_background(options)
    with ding.writer(bot.path.with_suffix(".lock")), poll_scope(cache_ttl(args.interval)), ExitStack() as stack:
        owner.validate()
        try:
            return watch_until_wake(args, config, stack=stack, bot=bot)
        except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
            bot.status["last_error"] = f"Watch failed ({type(exc).__name__})"
            if isinstance(exc, (KeyError, TypeError)):
                raise ValueError(bot.status["last_error"]) from exc
            raise
        finally:
            bot.update("stopped", bot.status["last_error"])


def watch(args, config: Config) -> int:
    with poll_scope(cache_ttl(getattr(args, "interval", 0))), ExitStack() as stack:
        return watch_until_wake(args, config, stack=stack)


def watch_until_wake(args, config: Config, own: tuple[str, Callable[[], list[dict]]] | None = None, *,
                     stack: ExitStack | None = None, bot: BotWatch | None = None) -> int:
    try:
        discarded = os.path.samestat(os.fstat(sys.stdout.fileno()), os.stat(os.devnull))
    except (AttributeError, OSError, ValueError):
        discarded = False
    if discarded and (not bot or bot.until_ready):
        print("ding: watch stdout is /dev/null; use a pipe or a file so its batch is not lost", file=sys.stderr)
        return 3
    repo = bot.owner.repo if bot else config.repository()
    role, path = target(args, config, repo)
    background = bot is not None or getattr(args, "watch_worker", False)
    moved_exit = 0 if bot else ROLE_MOVED if background else 3
    moved = bot.moved if bot else holder_check(config, repo, role)
    if message := moved():
        print(f"ding: {message}; this watch is not started", file=sys.stderr)
        return moved_exit
    checkout = args.checkout or config.root
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.with_suffix(".lock").open("w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print(f"ding: another watch is using {path}; stop it before starting a new one", file=sys.stderr)
        return 3
    if stack is not None:
        stack.callback(lock.close)
    if own is None and stack is not None and not bot:
        own = own_inbox(stack)
    started = now()
    state = (json.loads(path.read_text()) if path.exists()
             else {"since": args.since or started, "seen": [], "stale": []})
    if state.get("watch_repo", repo) != repo:
        raise ValueError("Watch cursor belongs to another kitchen. Retry with the default state path")
    since, seen, reported = state["since"], state["seen"], set(state.get("stale", []))
    seen = seen if isinstance(seen, dict) else dict.fromkeys(seen, "")
    observed, idle_reported = state.get("idle_observed", {}), set(state.get("idle_reported", []))
    design_reported = set(state.get("design_reported", []))
    unrouted_reported = set(state.get("unrouted_reported", []))
    waiter_reported = set(state.get("waiter_reported", []))
    wait_reported, wait_checked = set(state.get("wait_reported", [])), set()
    close_reported, close_checked = set(state.get("close_reported", [])), set()
    pr_reported, pr_observed = set(state.get("pr_reported", [])), state.get("pr_observed", {})
    stalled_reported = state.get("stalled_reported", {})
    from dkitchen import roles
    watched = role if role is not None else config.roles.orchestrator
    standing = roles.canonical(watched, config)

    def commit_lock():
        return roles.role_lock(repo, standing) if standing else nullcontext()

    commands = [command for command in config.watch.commands
                if role_variants(command.role or config.roles.orchestrator, config) & role_variants(watched, config)]
    command_observed, command_due, command_failed = state.get("command_output", {}), {}, set()
    job_stall_reported, job_overrun_reported = set(state.get("job_stall_reported", [])), set(state.get("job_overrun_reported", []))
    skip = set(args.skip_issue) | ({config.log.issue} if config.log.issue else set())
    # Label changes made while the orchestrator was handling the last batch are its own; skip them.
    labels_since = state.get("labels_since", max(since, started) if path.exists() else since)
    # Pin the starting point before the first poll. The holder can change while a batch settles.
    if bot or (not args.state and not state.get("watch_repo")) or (background and not path.exists()):
        with commit_lock():
            if moved():
                return moved_exit
            if not args.state and not state.get("watch_repo"):
                if bot and path.exists() and "-" in repo:
                    raise ValueError("Ambiguous legacy cursor. Start a native watch in the original kitchen first")
                state["watch_repo"] = repo
            if bot:
                _publish_pending(path, state, **bot.owner.route)
            state["labels_since"] = labels_since
            _replace(path, state, durable=True)
            if bot:
                bot.update("running")
    detail = (f"comments and PRs since {since}, labels since {labels_since}" if role is None
              else f"requests and handoffs to {role!r} since {since}")
    also = " and this session's inbox" if own else ""
    external = [view.code_repo() for view in config.code_configs() if view.split]
    codes = f" and its code repo{'s' if len(external) > 1 else ''} {', '.join(external)}" if external else ""
    print(f"Watching {repo}{codes}: {detail}{also}", file=sys.stderr)

    def report_wake_alerts() -> int | None:
        if role is not None:
            return None
        reported = set(state.get("wake_alerts_reported", []))
        alerts = pending_wake_alerts(repo, reported, skip)
        if not alerts:
            return None
        # A local wake must not advance the GitHub cursor, even while the API is unavailable.
        with commit_lock():
            if moved():
                return moved_exit
            state["wake_alerts_reported"] = sorted(reported | alerts.keys())
            if bot:
                bot.commit(path, state, list(alerts.values()))
            else:
                for line in alerts.values():
                    print(line, flush=True)
                _replace(path, state, durable=True)
                return 0
        return 0 if bot.notify_ready() else None

    def nap(seconds: float) -> int | None:
        """Sleep until the next poll or return the watch exit code on an inbox wake."""
        if background:
            deadline = time.monotonic() + seconds
            while seconds > 0:
                if bot and bot.notify_ready():
                    return 0
                time.sleep(min(seconds, INBOX_POLL_SECONDS))
                seconds = deadline - time.monotonic()
                if moved():
                    break
            return None
        if own is None:
            time.sleep(seconds)
            return None
        remaining = seconds
        while True:
            if messages := own[1]():
                return woken_by_inbox(messages)
            if remaining <= 0:
                return None
            step = min(INBOX_POLL_SECONDS, remaining)
            before = time.monotonic()
            time.sleep(step)
            remaining -= max(step, time.monotonic() - before)

    def woken_by_inbox(messages: list[dict]) -> int:
        with commit_lock():
            if message := moved():
                print(f"{message}; this watch exits without advancing its state")
                return moved_exit
            if not path.exists():
                # A first watch keeps its start, so the next one still reports what GitHub had meanwhile.
                path.write_text(json.dumps(state, ensure_ascii=False))
            if inbox.show(own[0], messages, sys.stdout, heading=True):
                print("After handling them, start the watch again with the same command.")
            else:
                print("Inbox messages already consumed. Restart the watch with the same command.")
            return 0

    def read_while(poll: Callable[[], SimpleNamespace]) -> tuple[SimpleNamespace | None, list[dict]]:
        """Run one poll; with an inbox, return its messages as soon as any arrive, without waiting for the poll.

        An orchestrator's poll can take minutes. A poll cut short leaves the state as it was, so the next watch
        finds the same GitHub activity again; the abandoned daemon thread dies with the process.
        """
        if own is None and not background:
            return poll(), []
        outcome: dict = {}

        def run() -> None:
            try:
                outcome["result"] = context.run(poll)
            except BaseException as error:  # re-raised in the watch's own thread
                outcome["error"] = error
        context = copy_context()
        if bot and bot.until_ready:
            context.run(BOT_NOTIFICATION.set, True)
        worker = threading.Thread(target=run, name="ding-watch-poll", daemon=True)
        worker.start()
        while True:
            worker.join(INBOX_POLL_SECONDS)
            if not worker.is_alive():
                break
            if background and (moved() or (bot and bot.notify_ready())):
                return None, []
            if own and (messages := own[1]()):
                return None, messages
        if "error" in outcome:
            raise outcome["error"]
        return outcome["result"], []

    if own and (messages := own[1]()):
        return woken_by_inbox(messages)
    role_inbox_reported = set(state.get("role_inbox_reported", []))
    errors = 0
    last_rate_limit_log: tuple[str, int] | None = None
    threshold = (config.watch.idle_minutes or config.watch.design_answer_minutes or config.watch.unrouted_wait_minutes
                 or config.watch.executor_listener_minutes)
    idle_every = min(threshold * 20, 900) if role is None and threshold else float("inf")
    last_stale_at = state.get("last_stale_at")
    last_idle_at = state.get("last_idle_at")
    next_stale = next_due(last_stale_at, args.stale_every) if role is None else float("inf")
    next_idle = next_due(last_idle_at, idle_every) if role is None else float("inf")
    command_pending = command_observed
    while True:
        if message := moved():
            print(f"{message}; this watch exits without advancing its state")
            return moved_exit
        if bot and bot.notify_ready():
            return 0
        if (exit_code := report_wake_alerts()) is not None:
            return exit_code
        polled = now()
        RECENT.get().clear()

        def poll(polled_at=polled, since=since, labels_since=labels_since, seen=seen,
                 observed=observed, pr_observed=pr_observed, stalled_reported=stalled_reported,
                 command_observed=command_observed, next_stale=next_stale, next_idle=next_idle) -> SimpleNamespace:
            versions = {}
            found = collect(config, repo, since, labels_since, seen, skip, role, versions)
            pr_found, pr_pending = pr_wakes(config, config.code_repo(), role, pr_reported, pr_observed, skip)
            quiet, idle_found, design_found, pending, stale_ids = [], [], [], observed, set()
            wait_found = finished_waits(config, repo, since, wait_reported, wait_checked, skip) if role is None else []
            close_found = closable_tickets(config, repo, since, close_reported, close_checked, skip) if role is None else []
            moment = time.time()
            job_stall_found, job_overrun_found = [], []
            if role is None:
                from dkitchen import ding
                job_runs = ding.registered_runs()
                job_stall_found = stalled_jobs(config, repo, job_runs, job_stall_reported, moment)
                job_overrun_found = overrun_jobs(config, repo, job_runs, job_overrun_reported, moment)
            unrouted_found, waiter_found, stalled_found, stalled_current = [], [], [], None
            role_inbox_found = []
            checked_at = time.monotonic()
            checked_stale, checked_idle = checked_at >= next_stale, checked_at >= next_idle
            checked_utc = now() if (checked_stale or checked_idle) else None
            if checked_stale:
                quiet = stale(config, repo, checkout, args.stale_hours, reported, skip)
                stale_ids = {id_ for _, _, id_ in quiet}
                stalled_found, stalled_current = stalled_wakes(config, repo, checkout, args.stalled_hours, stalled_reported, skip)
                quiet += stalled_found
            if checked_idle:
                idle_found, pending = idle(config, repo, checkout, observed, idle_reported, skip)
                design_found = unanswered_design(config, repo, design_reported, skip)
                quiet += [item for item in idle_found if item[2] not in {entry[2] for entry in quiet}]
                quiet += design_found
                unrouted_found = unrouted_waits(config, repo, checkout, unrouted_reported, skip)
                quiet += unrouted_found
                waiter_found = missing_waiters(config, repo, waiter_reported, skip)
                quiet += waiter_found
                role_inbox_found = unread_roles(config, repo, role_inbox_reported) if role is None else []
                quiet += role_inbox_found
            actionable = pr_found + wait_found + close_found + job_stall_found + job_overrun_found
            if any(wakes for _, _, wakes in found) or quiet or actionable:
                # A waking poll advances `since` to `polled_at`, so its listing must be read after that moment: a
                # cached one may predate it and would drop comments made in between. Settle batches comments only
                # when nothing found here can be acted on at once.
                if found and not actionable:
                    time.sleep(args.settle)
                polled_at = now()
                with poll_scope(0.0):
                    versions.clear()
                    found = collect(config, repo, since, labels_since, seen, skip, role, versions)
                    if bot and role is None:
                        wait_found = finished_waits(config, repo, since, wait_reported, wait_checked, skip)
                        close_found = closable_tickets(config, repo, since, close_reported, close_checked, skip)
            else:
                # A command alone can wake immediately, but a cached GitHub listing cannot advance the cursor.
                polled_at = since
            command_found, command_pending = command_wakes(commands, checkout, command_observed, command_due,
                                                           command_failed)
            quiet += pr_found + wait_found + close_found + job_stall_found + job_overrun_found + command_found
            return SimpleNamespace(
                polled=polled_at, versions=versions, found=found, quiet=quiet, pending=pending, pr_pending=pr_pending,
                command_pending=command_pending, stale_ids=stale_ids, stalled_found=stalled_found,
                stalled_current=stalled_current, idle_found=idle_found, design_found=design_found,
                unrouted_found=unrouted_found, waiter_found=waiter_found, role_inbox_found=role_inbox_found,
                wait_found=wait_found, close_found=close_found, pr_found=pr_found,
                job_stall_found=job_stall_found, job_overrun_found=job_overrun_found,
                checked_at=checked_at, checked_utc=checked_utc, checked_stale=checked_stale, checked_idle=checked_idle)

        try:
            result, messages = read_while(poll)
            if background and result is None:
                return moved_exit
            if bot and bot.status["state"] == "error":
                bot.update("running")
            errors = 0
            last_rate_limit_log = None
        except github.RateLimitError as limit:
            if bot:
                bot.update("error", "GitHub rate limit")
            wait = max(0.0, limit.reset_at - time.time()) + rate_limit_jitter()
            key = (limit.resource, int(limit.reset_at))
            if key != last_rate_limit_log:
                last_rate_limit_log = key
                inbox_note = " (inbox still active)" if own is not None else ""
                print(f"{polled} {limit}; sleeping {wait:.0f}s before resuming{inbox_note}",
                      file=sys.stderr)
            remaining = wait
            step = max(args.interval, 30.0) if args.interval > 0 else remaining
            while remaining > 0:
                chunk = min(remaining, step)
                if (exit_code := nap(chunk)) is not None:
                    return exit_code
                remaining -= chunk
                if remaining > 0 and (exit_code := report_wake_alerts()) is not None:
                    return exit_code
                if remaining > 0 and (message := moved()):
                    print(f"{message}; this watch exits without advancing its state")
                    return moved_exit
            continue
        except (RuntimeError, OSError, ValueError, KeyError, subprocess.TimeoutExpired) as error:
            if background and (moved() or (bot and bot.notify_ready())):
                return moved_exit
            errors += 1
            if bot:
                bot.update("error", f"Poll {errors} failed ({type(error).__name__})")
            detail = type(error).__name__ if bot and bot.until_ready else error
            print(f"{polled} poll failed {errors}/{args.max_errors}: {detail}", file=sys.stderr)
            if errors >= args.max_errors:
                print(f"{errors} polls failed in a row; the watch exits without advancing its state. "
                      "Rerun the same command once fixed.")
                return 2
            if (exit_code := nap(min(args.interval, idle_every))) is not None:
                return exit_code
            continue
        if messages:
            return woken_by_inbox(messages)
        polled, found, quiet, pending = result.polled, result.found, result.quiet, result.pending
        pr_pending, command_pending, stale_ids = result.pr_pending, result.command_pending, result.stale_ids
        stalled_found, stalled_current = result.stalled_found, result.stalled_current
        idle_found, design_found, unrouted_found = result.idle_found, result.design_found, result.unrouted_found
        waiter_found, role_inbox_found = result.waiter_found, result.role_inbox_found
        wait_found, close_found, pr_found = result.wait_found, result.close_found, result.pr_found
        job_stall_found, job_overrun_found = result.job_stall_found, result.job_overrun_found
        checked_at, checked_stale, checked_idle = result.checked_at, result.checked_stale, result.checked_idle
        if checked_stale:
            next_stale = time.monotonic() + args.stale_every
            last_stale_at = result.checked_utc
        if checked_idle:
            next_idle = checked_at + idle_every
            last_idle_at = result.checked_utc
        wakes = any(wakes for _, _, wakes in found) or bool(quiet)
        if stalled_current is not None:
            # Items no longer stalled are forgotten, so one that stalls again is reported at once.
            stalled_now = {key: stalled_reported[key] for key in stalled_current if key in stalled_reported}
            stalled_now.update({key: polled for _, _, key in stalled_found})  # any found item makes this poll wake
        else:
            stalled_now = stalled_reported
        changed = (pending != observed or pr_pending != pr_observed or stalled_now != stalled_reported
                   or command_pending != command_observed
                   or last_stale_at != state.get("last_stale_at")
                   or last_idle_at != state.get("last_idle_at"))
        stalled_reported = stalled_now
        observed, pr_observed, command_observed = pending, pr_pending, command_pending
        messages = own[1]() if wakes and own else []
        with commit_lock() if wakes or changed else nullcontext():
            if message := moved():
                print(f"{message}; this watch exits without advancing its state")
                return moved_exit
            batch = []
            if wakes:
                batch = [line for _, line in sorted((stamp, line) for stamp, line, _ in found + quiet)]
                if bot:
                    labels_since = max(labels_since, polled)
                    state["labels_since"] = labels_since
                else:
                    for line in batch:
                        print(line)
                    if messages:
                        inbox.show(own[0], messages, sys.stdout, heading=True)
                    print(f"{len(batch)} items ({since} to {polled}). "
                          "After handling them, start the watch again with the same command.")
                    state.pop("labels_since", None)
                # A line stamped after the poll stays in the next query window, so it stays seen until the clock passes it.
                lines = {**seen, **{result.versions.get(line, line): time_ for time_, line, _ in found}}
                since, seen = polled, {line: stamp for line, stamp in lines.items() if stamp >= polled}
                reported.update(stale_ids)
                state.update(since=since, seen=seen, stale=sorted(reported))
                for key, previous, new in (
                    ("idle_reported", idle_reported, idle_found),
                    ("design_reported", design_reported, design_found),
                    ("unrouted_reported", unrouted_reported, unrouted_found),
                    ("waiter_reported", waiter_reported, waiter_found),
                    ("role_inbox_reported", role_inbox_reported, role_inbox_found),
                    ("wait_reported", wait_reported, wait_found),
                    ("close_reported", close_reported, close_found),
                    ("pr_reported", pr_reported, pr_found),
                    ("job_stall_reported", job_stall_reported, job_stall_found),
                    ("job_overrun_reported", job_overrun_reported, job_overrun_found),
                ):
                    previous.update(item[2] for item in new)
                    state[key] = sorted(previous)
            if changed and not wakes:
                state["labels_since"] = labels_since
            if wakes or changed:
                state["idle_observed"] = observed
                state["pr_observed"] = pr_observed
                state["stalled_reported"] = stalled_reported
                state["command_output"] = command_observed
                if last_stale_at is not None:
                    state["last_stale_at"] = last_stale_at
                if last_idle_at is not None:
                    state["last_idle_at"] = last_idle_at
                if bot:
                    bot.commit(path, state, batch)
                else:
                    tmp = path.with_suffix(".tmp")
                    tmp.write_text(json.dumps(state, ensure_ascii=False))
                    tmp.replace(path)
        if wakes and not bot:
            return 0
        delay = min(args.interval, max(0, next_stale - time.monotonic()), max(0, next_idle - time.monotonic()),
                    *(max(0, command_due[command.run] - time.monotonic()) for command in commands))
        if (exit_code := nap(delay)) is not None:
            return exit_code
