"""The orchestrator's routine GitHub writes, each checked step by step.

- review: post a review comment on the PR and write its verdict as the review_check status on the reviewed HEAD.
- merge: merge a reviewed PR at the reviewed HEAD and print the merge commit; refuses drafts, moved HEADs,
  wrong bases, and unsuccessful required or review checks. With [merge] refresh, the repo's refresh command runs
  first, against the default-branch tip, and a nonzero exit refuses.
- relay: send a message to a ticket's executor with `ding send`, then leave the matching ticket comment. By default
  the message goes into the executor's current turn and replaces the orchestrator's relays still queued for it.
  Orca Chats require --queue, enforced by the same send operation before contacting the Chat.
- log: post one entry to the orchestrator log, stamped with the current UTC time.
Relay and log comments carry the orchestrator signature; review comments identify the reviewed commit.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
import json
import re
import shlex
import subprocess
import sys
import threading

from dkitchen import ding, kitchens, truncate, watch
from dkitchen.config import Config


def signed(text: str, config: Config) -> str:
    signature = config.roles.signature(config.roles.orchestrator)
    text = text.strip()
    return text if text.startswith(signature.rstrip()) else signature + text


def log_body(items: list[str], pending: list[str], moment: datetime, config: Config) -> str:
    roles = config.roles
    lines = [f"{roles.signature(roles.orchestrator)}{moment.astimezone(timezone.utc):%H:%M} UTC",
             *(f"- {item}" for item in items),
             f"- {config.log.pending}{roles.separator}{'; '.join(pending) or config.status.none}"]
    return "\n".join(lines)


def call(config: Config, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, cwd=config.root, text=True, capture_output=True)


_DEFAULT_CALL = call


def fail(message: str) -> int:
    print(f"ding: {message}", file=sys.stderr)
    return 1


def comment(config: Config, repo: str, issue: int, body: str) -> int:
    result = call(config, "gh", "issue", "comment", str(issue), "--repo", repo, "--body", body)
    if result.returncode:
        return fail(f"comment failed: {result.stderr.strip()}")
    print(result.stdout.strip())
    return 0


def head_checks(config: Config, repo: str, sha: str, *,
                timestamps: dict[str, str] | None = None,
                include_required: bool = True) -> dict:
    """Read the latest check runs and statuses on the exact reviewed commit, without polling."""
    required = config.merge.required_checks if include_required else ()
    if not (required or config.merge.review_check):
        return {}
    endpoints = ("check-runs?filter=latest&per_page=100", "status?per_page=100")
    outcomes: list[tuple[object, Exception | None]] = [(None, None), (None, None)]

    def fetch(index: int, endpoint: str) -> None:
        try:
            outcomes[index] = (
                call(config, "gh", "api", "--paginate", "--slurp", f"repos/{repo}/commits/{sha}/{endpoint}"),
                None,
            )
        except Exception as exc:
            outcomes[index] = (None, exc)

    workers = [threading.Thread(target=fetch, args=(index, endpoint), daemon=True)
               for index, endpoint in enumerate(endpoints)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()
    results = []
    for value, exc in outcomes:
        if exc is not None:
            raise exc
        results.append(value)
    checks = {}
    for endpoint, result in zip(endpoints, results):
        if result.returncode:
            raise RuntimeError(f"cannot read required checks on {sha}: {result.stderr.strip()}")
        for page in json.loads(result.stdout):
            if endpoint.startswith("check-runs"):
                for run in page["check_runs"]:
                    if run["head_sha"] == sha:
                        conclusion = run["conclusion"] if run["status"] == "completed" else "pending"
                        checks.setdefault(run["name"], []).append((conclusion, run["html_url"]))
            elif page["sha"] == sha:
                for status in page["statuses"]:
                    checks.setdefault(status["context"], []).append((status["state"], status["target_url"]))
                    if timestamps is not None and status["state"] == "success":
                        raw = status.get("updated_at")
                        if not isinstance(raw, str) or not raw.strip():
                            raw = status.get("created_at")
                        stamp = raw.strip() if isinstance(raw, str) else ""
                        if stamp and stamp > timestamps.get(status["context"], ""):
                            timestamps[status["context"]] = stamp
    return checks


def default_branch(config: Config, repo: str) -> str:
    if call is _DEFAULT_CALL:
        from dkitchen import github
        try:
            data = github.rest_get(f"repos/{repo}", ttl=0.0)
        except github.RateLimitError:
            raise
        except RuntimeError as error:
            raise RuntimeError(f"cannot read default branch: {error}") from error
        branch = data["default_branch"]
    else:
        result = call(config, "gh", "api", f"repos/{repo}")
        if result.returncode:
            raise RuntimeError(f"cannot read default branch: {result.stderr.strip()}")
        branch = json.loads(result.stdout)["default_branch"]
    if not isinstance(branch, str) or not branch:
        raise ValueError("repository has no default branch")
    return branch


def readiness(config: Config, repo: str, pr: dict, branch: str, checks: dict | None = None, *,
              timestamps: dict[str, str] | None = None,
              include_required: bool = True) -> dict:
    """GitHub facts on this HEAD, shared by merge, watch and waits."""
    reasons = []
    if pr["state"] != "OPEN":
        reasons.append(f"PR is {pr['state']}")
    if pr["isDraft"]:
        reasons.append("PR is a draft")
    if pr["baseRefName"] != branch:
        reasons.append(f"PR base is {pr['baseRefName']}, not repository default branch {branch}")
    pending_only = not reasons
    sha = pr["headRefOid"]
    checks = (head_checks(config, repo, sha, timestamps=timestamps, include_required=include_required)
              if checks is None else checks)
    required = ((config.merge.required_checks if include_required else ())
                + ((config.merge.review_check,) if config.merge.review_check else ()))
    for name in dict.fromkeys(required):
        for state, url in checks.get(name, [("missing", None)]):
            if state in {"pending", "missing", None}:
                reasons.append(f"check {name} has not finished on {sha} ({state or 'pending'})"
                               + (f": {url}" if url else ""))
            elif state != "success":
                pending_only = False
                reasons.append(f"check {name} is {state} on {sha}" + (f": {url}" if url else ""))
    review = [state for state, _ in checks.get(config.merge.review_check, [])]
    review_state = "missing"
    if review:
        review_state = "success" if all(state == "success" for state in review) else "pending"
        if "failure" in review:
            review_state = "failure"
    return {"ready": not reasons, "reasons": reasons, "review": review_state,
            "pending_only": bool(reasons) and pending_only}


_REPO_PAT = r"[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9_.-]+"
_ONE_REF_PAT = (
    rf"(?:\[[^\]]*\]\(https://github\.com/{_REPO_PAT}/issues/[1-9][0-9]*(?:#[\w-]+)?\)"
    rf"|https://github\.com/{_REPO_PAT}/issues/[1-9][0-9]*(?![0-9A-Za-z_])(?:#[\w-]+)?"
    rf"|{_REPO_PAT}#[1-9][0-9]*(?![0-9A-Za-z_])"
    r"|#[1-9][0-9]*(?![0-9A-Za-z_]))"
)
_REF_SEP_PAT = r"(?:[ \t]*[,，][ \t]*(?:(?:and|&)[ \t]+)?|[ \t]*[、/;；][ \t]*|[ \t]+(?:and|&)[ \t]+)"
_REF_LIST_PAT = rf"({_ONE_REF_PAT}(?:{_REF_SEP_PAT}{_ONE_REF_PAT})*)"

_DIRECTIVE_RE = re.compile(
    r"(?<![A-Za-z0-9_-])(?:clos(?:e[sd]?)|fix(?:e[sd])?|resolv(?:e[sd]?)|refs?)"
    rf"(?:\*{{1,2}})?(?:[ \t]*[:：](?:\*{{1,2}})?[ \t]*|[ \t]+){_REF_LIST_PAT}",
    re.IGNORECASE,
)
_TICKET_LINE_RE = re.compile(
    r"^[ \t]*(?:[-*+][ \t]+)?(?:\*{1,2})?"
    r"(?:(?:母|父|子|关联|对应)?票|parent[ \t]+ticket|tickets?|issues?)"
    rf"(?:\*{{1,2}})?[ \t]*[:：](?:\*{{1,2}})?[ \t]*{_REF_LIST_PAT}",
    re.IGNORECASE,
)
_EXTRACT_REF_RE = re.compile(
    rf"\[[^\]]*\]\(https://github\.com/({_REPO_PAT})/issues/([1-9][0-9]*)(?:#[\w-]+)?\)"
    rf"|https://github\.com/({_REPO_PAT})/issues/([1-9][0-9]*)(?![0-9A-Za-z_])(?:#[\w-]+)?"
    rf"|({_REPO_PAT})#([1-9][0-9]*)(?![0-9A-Za-z_])"
    r"|#([1-9][0-9]*)(?![0-9A-Za-z_])"
)
_INLINE_CODE_RE = re.compile(r"(?<!`)(`+)(?!`)(?:(?!\1).)+?(?<!`)\1(?!`)")


def _non_code_lines(text: str) -> list[str]:
    """Return lines outside fenced code blocks with inline backtick code spans blanked out."""
    lines: list[str] = []
    fence: str | None = None
    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        stripped = line.lstrip(" \t")
        if fence is None:
            match = re.match(r"^(`{3,}|~{3,})", stripped)
            if match:
                fence = match.group(1)
                continue
            lines.append(_INLINE_CODE_RE.sub(" ", line))
        elif stripped.startswith(fence) and not stripped.strip(fence[0]).strip():
            fence = None
    return lines


def _same_repo(left: str, right: str) -> bool:
    return left.lower() == right.lower()


def linked_tickets(pr_body: str, default_repo: str, kitchen_repo: str | None = None) -> list[tuple[str, int]]:
    """Tickets explicitly linked by a PR body as `(repo, number)` pairs, deduplicated in order.

    Recognizes only explicit closing/reference directives (`Closes`/`Fixes`/`Resolves`/`Refs` and
    their tense variants) and line-start structured ticket lines (`票：`, `母票：`, `Ticket:`,
    `Issue:`, etc.). Bare `#N` in closing/reference directives binds to `default_repo`; bare `#N`
    in structured ticket lines binds to `kitchen_repo` (defaulting to `default_repo`); `owner/repo#N`
    and issue URLs bind to their explicit repository. Arbitrary prose mentions of `#N` are ignored.
    """
    if not pr_body:
        return []
    ticket_default = kitchen_repo or default_repo
    found: list[tuple[str, int]] = []
    seen: set[tuple[str, int]] = set()

    def add_refs(segment: str, bare_repo: str) -> None:
        for ref in _EXTRACT_REF_RE.finditer(segment):
            ref_repo = ref.group(1) or ref.group(3) or ref.group(5) or bare_repo
            number = int(ref.group(2) or ref.group(4) or ref.group(6) or ref.group(7))
            key = (ref_repo.lower(), number)
            if key not in seen:
                seen.add(key)
                found.append((ref_repo, number))

    for line in _non_code_lines(pr_body):
        ticket_line = _TICKET_LINE_RE.match(line)
        if ticket_line:
            add_refs(ticket_line.group(1), ticket_default)
            rest = line[ticket_line.end():]
        else:
            rest = line
        for match in _DIRECTIVE_RE.finditer(rest):
            add_refs(match.group(1), default_repo)
    return found


def _has_hold_label(labels: object, hold_label: str) -> bool:
    if not hold_label or not isinstance(labels, list):
        return False
    return any(isinstance(label, dict) and label.get("name") == hold_label for label in labels)


def _is_actionable_ruling(body: str, config: Config) -> bool:
    """True when `body` is a designer ruling whose type is in [rule] default_notify_types (ignoring record)."""
    if not body:
        return False
    lines = body.replace("\r\n", "\n").split("\n")
    if not lines[0].startswith(config.designer_signatures) or len(lines) < 2:
        return False
    prefix_re = re.compile(rf"^{re.escape(config.rule.type_label)}\s*[:：]\s*(.+?)\s*$")
    match = prefix_re.match(lines[1])
    if match is None:
        return False
    kind = match.group(1).strip()
    return kind in config.rule.default_notify_types


def _check_hold_and_rulings(config: Config, repo: str, pr: dict, reviewed_at: str | None, *,
                            ack_ruling: bool = False, cross_repo: bool = False) -> str | None:
    """Return a refusal message if PR or linked tickets carry hold-merge, fail lookup, or have post-review rulings."""
    hold_label = config.merge.hold_label
    if _has_hold_label(pr.get("labels"), hold_label):
        return f"PR carries hold label {hold_label!r}; remove it before merging"
    pr_body = pr.get("body") or ""
    if not pr_body:
        return None
    kitchen_repo = repo if cross_repo else (config.repository() if config.split else repo)
    tickets = linked_tickets(pr_body, repo, kitchen_repo=kitchen_repo)
    if not tickets:
        return None

    def ticket_label(ticket_repo: str, ticket: int) -> str:
        return f"{ticket_repo}#{ticket}" if cross_repo or not _same_repo(ticket_repo, repo) else f"#{ticket}"

    if hold_label:
        def check_hold(item: tuple[str, int]) -> str | None:
            ticket_repo, ticket = item
            label = ticket_label(ticket_repo, ticket)
            try:
                issue_res = call(config, "gh", "api", f"repos/{ticket_repo}/issues/{ticket}")
                if issue_res.returncode:
                    detail = (issue_res.stderr or issue_res.stdout).strip() or f"gh api exited {issue_res.returncode}"
                    return f"cannot read linked ticket {label} to check {hold_label!r} label: {detail}; merge refused"
                issue_data = json.loads(issue_res.stdout)
                if not isinstance(issue_data, dict):
                    raise TypeError(f"expected JSON object, got {type(issue_data).__name__}")
            except (RuntimeError, ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError) as error:
                return f"cannot read linked ticket {label} to check {hold_label!r} label: {error}; merge refused"
            if _has_hold_label(issue_data.get("labels"), hold_label):
                return f"linked ticket {label} carries hold label {hold_label!r}; remove it before merging"
            return None

        if len(tickets) == 1:
            if refusal := check_hold(tickets[0]):
                return refusal
        else:
            with ThreadPoolExecutor(max_workers=min(4, len(tickets))) as pool:
                for refusal in pool.map(check_hold, tickets):
                    if refusal:
                        return refusal

    if not ack_ruling:
        if not config.merge.review_check:
            print("ding: post-review ruling check skipped ([merge] review_check is not configured)", file=sys.stderr)
        elif not reviewed_at:
            print(f"ding: post-review ruling check skipped (status {config.merge.review_check!r} has no updated_at timestamp)",
                  file=sys.stderr)
        else:
            from dkitchen import rule

            def check_rulings(item: tuple[str, int]) -> str | None:
                ticket_repo, ticket = item
                label = ticket_label(ticket_repo, ticket)
                try:
                    comments = rule.comments_of(config, ticket_repo, ticket, since=reviewed_at)
                    if not isinstance(comments, list):
                        raise TypeError(f"expected JSON list, got {type(comments).__name__}")
                except (RuntimeError, ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError) as error:
                    return f"cannot read comments on linked ticket {label} to check post-review rulings: {error}; merge refused"
                post_rulings = [
                    c for c in comments
                    if isinstance(c, dict) and (c.get("created_at") or "") > reviewed_at
                    and _is_actionable_ruling(c.get("body") or "", config)
                ]
                if post_rulings:
                    summary = "\n".join(
                        f"  - {c.get('html_url', '')} ({c.get('created_at', '')}): {truncate(rule.first_line(c.get('body') or ''), 80)}"
                        for c in post_rulings
                    )
                    return (f"linked ticket {label} has {len(post_rulings)} post-review actionable ruling(s) after "
                            f"{reviewed_at}:\n{summary}\nVerify they are addressed, then rerun with --ack-ruling")
                return None

            if len(tickets) == 1:
                if refusal := check_rulings(tickets[0]):
                    return refusal
            else:
                with ThreadPoolExecutor(max_workers=min(4, len(tickets))) as pool:
                    for refusal in pool.map(check_rulings, tickets):
                        if refusal:
                            return refusal
    return None


def review(args, config: Config) -> int:
    """Record a verdict on a PR HEAD: as a PR comment and commit status, or, in a shared code repo, on its ticket."""
    explicit_repo = getattr(args, "repo", None)
    if explicit_repo is not None and not kitchens.REPO.fullmatch(explicit_repo):
        return fail(f"--repo must look like owner/name, not {explicit_repo!r}")
    if explicit_repo:
        config = config.for_code(explicit_repo)
    code_repo = config.code_repo() if explicit_repo is not None else None
    cross_repo = explicit_repo is not None and not _same_repo(explicit_repo, code_repo)
    if config.shared and not cross_repo and getattr(args, "ticket", None) is None:
        return fail(f"{code_repo or config.code_repo()} is shared, so a PR verdict goes on its ticket, not the PR: "
                    "add --ticket N, the ticket whose PR line names it")
    if not config.shared and not config.split and not cross_repo and getattr(args, "ticket", None) is not None:
        return fail(f"{code_repo or config.code_repo()} is not shared, so a PR verdict goes on the PR; drop --ticket")
    if (not config.shared or cross_repo) and not config.merge.review_check:
        return fail("ding review requires [merge] review_check")
    repo = explicit_repo if cross_repo else (code_repo or config.code_repo())
    result = call(config, "gh", "pr", "view", str(args.pr), "--repo", repo, "--json", "headRefOid")
    if result.returncode:
        return fail(f"cannot read PR HEAD: {result.stderr.strip()}")
    try:
        sha = json.loads(result.stdout)["headRefOid"]
        if not isinstance(sha, str) or not sha:
            raise ValueError("missing HEAD")
    except (ValueError, KeyError, TypeError) as error:
        return fail(f"cannot read PR HEAD: {error}")
    if not args.sha or not sha.startswith(args.sha):
        return fail(f"PR #{args.pr} HEAD is now {sha}, not the reviewed {args.sha}; review it again")
    line = config.merge.review_pass if args.verdict == "pass" else config.merge.review_changes
    if config.shared and not cross_repo:
        from dkitchen import outbound, verdict

        try:
            linked = outbound.links(config, args.ticket).prs
        except (RuntimeError, ValueError, KeyError, TypeError) as error:
            return fail(f"cannot read #{args.ticket}: {error}. Nothing posted")
        if not any(_same_repo(pr_repo, repo) and pr_num == args.pr for pr_repo, pr_num in linked):
            return fail(f"#{args.ticket} has no PR line for {repo}#{args.pr}; `ding pr` writes one when it opens "
                        "the PR. Nothing posted")
        return verdict.review_ticket(args, config, f"{line.replace('{sha}', sha[:8])} ({repo}#{args.pr})")
    body = f"{line.replace('{sha}', sha[:8])}\n\n{Path(args.body_file).read_text(encoding='utf-8')}"
    if config.split and not cross_repo:
        from dkitchen import outbound

        try:
            found = outbound.links(config, args.ticket) if args.ticket is not None else None
            if found is not None and not any(_same_repo(pr_repo, repo) and pr_num == args.pr for pr_repo, pr_num in found.prs):
                return fail(f"#{args.ticket} has no PR line for {repo}#{args.pr}; `ding pr` writes one when it opens "
                            "the PR. No comment, no status")
            outbound.refuse_leaks(config, body, found)
        except (RuntimeError, ValueError, KeyError, TypeError) as error:
            return fail(f"{error}. No comment, no status")
    result = call(config, "gh", "api", f"repos/{repo}/issues/{args.pr}/comments", "-f", f"body={body}")
    if result.returncode:
        return fail(f"review comment failed: {result.stderr.strip()}; no status written")
    try:
        url = json.loads(result.stdout)["html_url"]
        if not isinstance(url, str) or not url:
            raise ValueError("missing comment URL")
    except (ValueError, KeyError, TypeError) as error:
        return fail(f"cannot read review comment response: {error}; inspect PR #{args.pr} before retrying; no status written")
    result = call(config, "gh", "api", f"repos/{repo}/statuses/{sha}",
                  "-f", f"state={'success' if args.verdict == 'pass' else 'failure'}",
                  "-f", f"context={config.merge.review_check}", "-f", f"target_url={url}")
    if result.returncode:
        return fail(f"review status failed: {result.stderr.strip()}; comment exists at {url}")
    print(f"{url}\n{config.merge.review_check}: {args.verdict} on {sha}")
    return 0


REFRESH_RUNS = 3
REFRESH_LINES = 20


def branch_tip(config: Config, repo: str, branch: str) -> str:
    result = call(config, "gh", "api", f"repos/{repo}/git/ref/heads/{branch}")
    if result.returncode:
        raise RuntimeError(f"cannot read the tip of {branch}: {result.stderr.strip()}")
    sha = json.loads(result.stdout)["object"]["sha"]
    if not isinstance(sha, str) or not sha:
        raise ValueError(f"{branch} has no tip commit")
    return sha


def refresh(config: Config, repo: str, number: int, pr: dict, branch: str) -> str | None:
    """Run [merge] refresh until the default-branch tip holds still across a run; return why the merge is refused.

    Each run gets the tip it must validate against as {tip}; the merge is safe only if that same tip is still the
    tip afterwards. The command may replace a status on the HEAD, so the required checks are read again after each run.
    """
    if config.split and config.code_root is None:
        return f"{repo}'s checkout is not linked on this machine, so refresh cannot run; run `ding kitchen link` first"
    sha = pr["headRefOid"]
    tip = branch_tip(config, repo, branch)
    for _ in range(REFRESH_RUNS):
        argv = config.merge.refresh_argv(number, sha, tip)
        print(f"ding: refresh against {branch} {tip[:8]}: {shlex.join(argv)}", file=sys.stderr, flush=True)
        try:
            # The refresh command validates the code, so it runs in the code repo's checkout.
            result = call(replace(config, root=config.code_root) if config.split else config, *argv)
        except OSError as error:
            return f"refresh could not run ({shlex.join(argv)}): {error}; merge refused"
        if result.returncode:
            lines = "\n".join((result.stdout + result.stderr).strip().splitlines()[-REFRESH_LINES:])
            return (f"refresh exited {result.returncode} against {branch} {tip[:8]} ({shlex.join(argv)}); merge refused"
                    + (f"\n{lines}" if lines else ""))
        last = result.stdout.strip().splitlines()[-1:]
        print(f"ding: refresh passed{': ' + last[0] if last else ''}", file=sys.stderr, flush=True)
        failures = readiness(config, repo, pr, branch)["reasons"]
        if failures:
            return "PR readiness blocks merge after refresh:\n" + "\n".join(failures)
        latest = branch_tip(config, repo, branch)
        if latest == tip:
            return None
        tip = latest
    return f"{branch} kept moving: its tip changed during each of {REFRESH_RUNS} refresh runs; merge refused, try again later"


def merge(args, config: Config) -> int:
    explicit_repo = getattr(args, "repo", None)
    if explicit_repo is not None and not kitchens.REPO.fullmatch(explicit_repo):
        return fail(f"--repo must look like owner/name, not {explicit_repo!r}")
    if explicit_repo:
        config = config.for_code(explicit_repo)
    code_repo = config.code_repo()
    cross_repo = explicit_repo is not None and not _same_repo(explicit_repo, code_repo)
    repo = explicit_repo if cross_repo else code_repo
    if config.merger == "team" and not cross_repo:
        return fail(f"the team merges PRs in {repo} ([merge] by = team{'' if config.merge.by else ', the default for a shared code repo'}); "
                    "nothing done")

    def view() -> dict:
        result = call(config, "gh", "pr", "view", str(args.pr), "--repo", repo, "--json",
                      "isDraft,state,headRefOid,mergeCommit,body,baseRefName,labels")
        if result.returncode:
            raise RuntimeError(result.stderr.strip())
        return json.loads(result.stdout)

    try:
        pr = view()
        if pr["state"] == "MERGED":
            return fail(f"PR #{args.pr} was already merged as {pr['mergeCommit']['oid']}; nothing done")
        if not args.sha or not pr["headRefOid"].startswith(args.sha):
            return fail(f"PR #{args.pr} HEAD is now {pr['headRefOid']}, not the reviewed {args.sha}; review it again")
        if pr["isDraft"]:
            return fail(f"PR #{args.pr} is a draft and cannot be merged; its author marks it ready with gh pr ready first")
        if pr["state"] != "OPEN":
            return fail(f"PR #{args.pr} is {pr['state']} and cannot be merged")
        branch = default_branch(config, repo)
        if pr["baseRefName"] != branch:
            return fail(f"PR base is {pr['baseRefName']}, not repository default branch {branch}")
        timestamps: dict[str, str] = {}
        failures = readiness(config, repo, pr, branch, timestamps=timestamps,
                             include_required=not cross_repo)["reasons"]
        if failures:
            return fail("PR readiness blocks merge:\n" + "\n".join(failures))
        reviewed_at = timestamps.get(config.merge.review_check) if config.merge.review_check else None
        blocked = _check_hold_and_rulings(
            config, repo, pr, reviewed_at,
            ack_ruling=getattr(args, "ack_ruling", False),
            cross_repo=cross_repo,
        )
        if blocked:
            return fail(blocked)
        if config.merge.refresh:
            if cross_repo:
                print(f"ding: skipping [merge] refresh for cross-repo {repo}", file=sys.stderr)
            else:
                refused = refresh(config, repo, args.pr, pr, branch)
                if refused:
                    return fail(refused)
        result = call(config, "gh", "pr", "merge", str(args.pr), "--repo", repo, "--merge",
                      "--match-head-commit", pr["headRefOid"])
        if result.returncode:
            return fail(f"merge failed: {(result.stderr or result.stdout).strip()}")
        pr = view()
    except (RuntimeError, ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError) as error:
        return fail(f"cannot read PR #{args.pr}: {error}")
    if pr["state"] != "MERGED":
        return fail(f"the merge command succeeded, but PR #{args.pr} is {pr['state']}; find out why before logging it")
    print(f"PR #{args.pr} merged as {pr['mergeCommit']['oid']}")
    return 0


def relay(args, config: Config) -> int:
    repo = config.repository()
    ding.guard_dispatch(repo, args.ticket)
    if args.to and ding.orca_owner_threads(repo, args.ticket, ding.ticket_owners(repo, args.ticket)):
        return fail("This ticket has an Orca executor. Omit --to and use ding relay --queue to reach its current owner.")
    message = ding.message_text(args.message, args.message_file, None)
    target = args.to or f"{repo}#{args.ticket}"
    queue = getattr(args, "queue", False)
    text = signed(message, config)
    if not queue:
        signature = config.roles.signature(config.roles.orchestrator)
        text = f"{signature}{config.relay.superseding}\n{text[len(signature.rstrip()):].lstrip()}"
    send = ["send", target, "--from", config.roles.orchestrator, "--message", text]
    if not queue:
        send += ["--steer", "--supersede"]
    if getattr(args, "interrupt", False):
        send += ["--interrupt"]
    if args.socket:
        send += ["--socket", args.socket]
    code = ding.main(send)
    if code == ding.NO_LISTENER_EXIT:
        print(f"ding: {ding.no_listener_note(target)}", file=sys.stderr)
    elif code:
        return fail("ding send did not confirm delivery. No comment was left. "
                    "If a message ID was issued, check it with `ding delivery ID` before sending again.")
    if args.no_comment:
        return 0
    return comment(config, repo, args.ticket, signed(args.comment or message, config))


def log_is_empty(items: list[str], pending: list[str], config: Config) -> bool:
    """True when the entry says nothing: no item with text and no pending matter besides the "none" word."""
    return not any(item.strip() for item in items) and all(
        not matter.strip() or matter.strip() == config.status.none for matter in pending)


def log(args, config: Config) -> int:
    issue = args.issue or config.log.issue
    if issue is None:
        return fail("no orchestrator log ticket; set [log] issue in .dkitchen.toml or pass --issue")
    if config.log.issue is not None and issue != config.log.issue and not getattr(args, "force", False):
        return fail(f"#{issue} is not the orchestrator log ticket (#{config.log.issue}). Use `gh issue comment` for a "
                    f"note on a work ticket, or `ding relay --comment` when its executor should hear it too; or pass --force "
                    "to log here anyway")
    if log_is_empty(args.item, args.pending, config):
        print("ding: log entry is empty (no items, nothing pending); nothing posted", file=sys.stderr)
        return 0
    return comment(config, config.repository(), issue, log_body(args.item, args.pending, datetime.now(timezone.utc), config))
