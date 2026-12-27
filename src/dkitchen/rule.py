"""Post the designer's ruling on a ticket: check the draft, guard against overwriting, post, and notify.

Steps, each stopping the command before anything is sent when it fails:
- the draft opens with the designer's signature and a type line (`[rule]` in .dkitchen.toml);
- `ding check-refs` finds nothing wrong in it;
- with --reply-to, no comment came after the one answered (--force posts anyway); without it, the latest
  comment is shown as a hint;
- with --edit-body, the ticket body still equals the baseline file (--base).
Then it posts with gh, prints only the URL, and notifies the session named by --notify or the current holder of
--notify-role. By default, a comment whose type is among `[rule] notify_types` (default: the first type) notifies
the ticket's executor unless --no-notify is given. A failed notification never undoes the comment.
"""
from __future__ import annotations

import contextlib
import difflib
import json
import re
import sys
from types import SimpleNamespace
from urllib.parse import quote

from dkitchen import ding, refs, truncate
from dkitchen.config import Config
from dkitchen.orchestrate import call, fail

CLAUDE_ADDRESS = re.compile(r"^(?:uds|bridge|did):")
COMMENT_URL = re.compile(r"^https://\S+#issuecomment-\d+$")
COMMENT_ID = re.compile(r"(?:#issuecomment-)?(\d+)$")


def first_line(text: str) -> str:
    return next((line.strip() for line in text.splitlines() if line.strip()), "")


def format_problem(draft: str, config: Config) -> str | None:
    """Why the draft's first two lines are wrong, or None when they are right."""
    roles, rule = config.roles, config.rule
    lines = draft.split("\n")
    if not lines[0].startswith(config.designer_signatures):
        signatures = " or ".join(repr(signature) for signature in config.designer_signatures)
        return f"line 1 must start with {signatures}, not {truncate(lines[0], 40)!r}"
    label = f"{rule.type_label}{roles.separator}"
    if len(lines) < 2 or not lines[1].startswith(label):
        return f"line 2 must start with {label!r}, not {truncate(lines[1] if len(lines) > 1 else '', 40)!r}"
    kind = ruling_type(draft, config)
    if kind not in rule.types:
        return f"line 2 type {kind!r} must be one of: {', '.join(rule.types)}"
    return None


def ruling_type(draft: str, config: Config) -> str:
    """The type on line 2 of a draft whose first two lines `format_problem` accepts."""
    return draft.split("\n")[1][len(config.rule.type_label) + len(config.roles.separator):].strip()


def comments_of(config: Config, repo: str, ticket: int, *, since: str | None = None) -> list[dict]:
    query = f"since={quote(since, safe='')}&per_page=100" if since else "per_page=100"
    result = call(config, "gh", "api", "--paginate", "--slurp", f"repos/{repo}/issues/{ticket}/comments?{query}")
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or "cannot read the ticket's comments")
    return [comment for page in json.loads(result.stdout) for comment in page]


def comment_id(reply_to: str, repo: str, ticket: int) -> int:
    """The id in a comment URL or a bare id; refuses a link to another ticket."""
    if reply_to.startswith("http"):
        link = refs.LINK.fullmatch(reply_to.strip())
        if link is None or not link.group(4) or not link.group(4).startswith("issuecomment-"):
            raise ValueError(f"--reply-to {reply_to!r} is not an issue comment link")
        if (link.group(1), int(link.group(3))) != (repo, ticket):
            raise ValueError(f"--reply-to {reply_to!r} is not on {repo}#{ticket}")
    found = COMMENT_ID.search(reply_to.strip())
    if found is None:
        raise ValueError(f"--reply-to {reply_to!r} is neither a comment link nor a comment id")
    return int(found.group(1))


def guard_reply(config: Config, repo: str, ticket: int, args) -> int | None:
    """Stop (1) when a comment came after the one answered; otherwise show what the ticket's last comment is."""
    comments = comments_of(config, repo, ticket)
    if args.reply_to is None:
        if comments:
            latest = comments[-1]
            print(f"latest comment on #{ticket}: {latest['created_at']} {truncate(first_line(latest['body']), 100)!r} "
                  f"({latest['html_url']})", file=sys.stderr)
        else:
            print(f"#{ticket} has no comments yet", file=sys.stderr)
        return None
    target = comment_id(args.reply_to, repo, ticket)
    ids = [comment["id"] for comment in comments]
    if target not in ids:
        raise ValueError(f"comment {target} is not among the comments of {repo}#{ticket}")
    newer = comments[ids.index(target) + 1:]
    if not newer:
        return None
    for comment in newer:
        print(f"newer: {comment['html_url']} {truncate(first_line(comment['body']), 100)!r}", file=sys.stderr)
    if getattr(args, "force", False):
        print(f"{len(newer)} newer comment(s) after the one answered; posting anyway (--force)", file=sys.stderr)
        return None
    return fail(f"{len(newer)} comment(s) came after the one you answer; read them, then rerun (--force posts anyway). "
                "Nothing posted")


def notify(config: Config, args, ticket: int, url: str, draft: str) -> int:
    target = args.notify_role if args.notify_role is not None else args.notify
    hint = ""
    if target is None:
        if args.no_notify or args.edit_body or ruling_type(draft, config) not in config.rule.default_notify_types:
            return 0
        target = f"#{ticket}"
        hint = (f" It went to {target} because the ruling's type notifies by default; when a ruling of this type is "
                "not for the ticket's executor, pass --no-notify.")
    message = config.rule.notify.format(ticket=ticket, url=url, first_line=first_line(draft))
    if "{first_line}" not in config.rule.notify:
        message += "\n" + first_line(draft)
    return deliver(target, config.roles.designer, message, url, hint, repo=args.repo, bound_role=args.bound_role)


def deliver(target: str, sender: str, message: str, url: str, hint: str = "", *, repo: str, bound_role=None) -> int:
    """Send `message` about the comment at `url` with `ding send`; `no_listener` counts as queued, and a failure
    leaves the comment and exits 1."""
    try:
        with contextlib.redirect_stdout(sys.stderr):
            if bound_role:
                args = SimpleNamespace(role=target, sender=sender, socket=None,
                                       message=ding.message_text(message, None, sender))
                code = ding.send_task(args, bound_role=bound_role)
            else:
                # Keep bare ticket numbers in the repository that received the comment, including --repo.
                address = repo + target if target.startswith("#") else target
                code = ding.main(["send", address, "--from", sender, "--message", message])
    except SystemExit as error:
        code = error.code or 1
    except (OSError, ValueError, RuntimeError) as error:
        return fail(f"posted {url}, but the notification to {target} failed: {error}. The comment stays.")
    if code == ding.NO_LISTENER_EXIT:
        print(f"ding: posted {url}; {ding.no_listener_note(target)}", file=sys.stderr)
        return 0
    if code:
        return fail(f"posted {url}, but the notification to {target} failed or is unconfirmed (ding send exit {code}). "
                    f"Do not repost because the comment stays. If a message ID was issued, check it with "
                    f"`ding delivery ID` before sending again.{hint}")
    return 0


def normal(text: str) -> str:
    return text.replace("\r\n", "\n").rstrip("\r\n")


def edit_body(config: Config, repo: str, ticket: int, args, draft: str) -> int:
    """Replace the ticket body when it still equals the --base file, then check what was written back."""
    path = f"repos/{repo}/issues/{ticket}"

    def current() -> str:
        result = call(config, "gh", "api", path, "--jq", ".body")
        if result.returncode:
            raise RuntimeError(result.stderr.strip() or f"cannot read {repo}#{ticket}")
        return result.stdout[:-1] if result.stdout.endswith("\n") else result.stdout

    body = current()
    with open(args.base, encoding="utf-8") as handle:
        base = handle.read()
    if normal(body) != normal(base):
        changes = [line for line in difflib.unified_diff(normal(base).split("\n"), normal(body).split("\n"),
                                                         "--base", "ticket now", lineterm="", n=0)
                   if line[:1] in "+-" and line[:3] not in {"+++", "---"}]
        print("\n".join(changes[:6]) + ("\n…" if len(changes) > 6 else ""), file=sys.stderr)
        return fail(f"the body of {repo}#{ticket} changed since {args.base}; merge the change into the draft and "
                    "take a new baseline. Nothing edited")
    result = call(config, "gh", "issue", "edit", str(ticket), "--repo", repo, "--body-file", args.draft)
    if result.returncode:
        return fail(f"edit failed: {result.stderr.strip()}")
    url = result.stdout.strip()
    if current().rstrip("\n").encode("utf-8") != draft.rstrip("\n").encode("utf-8"):
        return fail(f"edited {url}, but the body read back differs from the draft; check the ticket before relying on it")
    print(url)
    return notify(config, args, ticket, url, draft)


def rule(args, config: Config) -> int:
    ticket = args.ticket
    if args.notify and CLAUDE_ADDRESS.search(args.notify):
        return fail(f"--notify {args.notify}: that is a SendMessage address; give the ticket, --notify-role NAME, "
                    "or the session id, whose inbox ding can reach. Nothing posted")
    args.bound_role = None
    if args.notify_role is not None:
        from dkitchen import roles
        try:
            args.bound_role = roles.assignment(args.notify_role, config)
        except ValueError as error:
            return fail(f"--notify-role {args.notify_role}: {error}. Nothing posted")
    try:
        with open(args.draft, encoding="utf-8") as handle:
            draft = handle.read()
    except (OSError, UnicodeDecodeError) as error:
        return fail(str(error))
    if not draft.strip():
        return fail(f"{args.draft} is empty")
    if not args.edit_body:
        problem = format_problem(draft, config)
        if problem:
            return fail(f"{args.draft}: {problem}. Nothing posted")
    try:
        repo = args.repo or config.repository()
        args.repo = repo
        if refs.check_refs(_refs_args(args), emit_json=False):
            return fail("check-refs found wrong or unreadable references; fix the draft. Nothing posted")
        if args.edit_body:
            return edit_body(config, repo, ticket, args, draft)
        stop = guard_reply(config, repo, ticket, args)
        if stop is not None:
            return stop
        result = call(config, "gh", "issue", "comment", str(ticket), "--repo", repo, "--body-file", args.draft)
    except (RuntimeError, ValueError, OSError, KeyError, TypeError) as error:
        return fail(f"{error}. Nothing posted")
    url = result.stdout.strip()
    if result.returncode:
        return fail(f"comment failed: {result.stderr.strip()}")
    if not COMMENT_URL.match(url):
        return fail(f"gh did not print a comment link (got {url!r}); look at the ticket before posting again")
    print(url)
    return notify(config, args, ticket, url, draft)


def _refs_args(args):
    """What `check_refs` reads from the options `rule` shares with `check-refs`."""
    return SimpleNamespace(draft=[args.draft], ref=args.ref, root=args.root, tolerance=args.tolerance,
                           repo=args.repo, offline=args.offline)
