"""Open a ticket from a draft: `ding check-refs` finds nothing wrong in it, then gh creates the issue.

With --parent the ticket opens as a sub-ticket: its body starts with the `[sessions] parent` line and it is attached
to the parent as a GitHub sub-issue. Nothing is created when the check finds a wrong reference.
"""
from __future__ import annotations

import re

from dkitchen import ding, refs
from dkitchen.config import Config
from dkitchen.orchestrate import call, fail

ISSUE_URL = re.compile(r"https://\S+/issues/\d+")


def ticket(args, config: Config) -> int:
    try:
        with open(args.draft, encoding="utf-8") as handle:
            body = handle.read()
    except (OSError, UnicodeDecodeError) as error:
        return fail(str(error))
    if not body.strip():
        return fail(f"{args.draft} is empty")
    try:
        repo = args.repo or config.repository()
        args.repo = repo
        if refs.check_refs(args, emit_json=False):
            return fail("check-refs found wrong or unreadable references; fix the draft. Nothing posted")
        if getattr(args, "show_recent", False) and not args.offline:
            ding.print_recent_open_issues(repo, exclude=args.parent)
        if args.parent is not None:
            parent_line = config.sessions.parent.format(parent=args.parent)
            number = ding.create_sub_issue(repo, args.parent, args.title, f"{parent_line}\n\n{body.rstrip()}",
                                           rerun=False)
            print(f"https://github.com/{repo}/issues/{number}")
            return 0
        result = call(config, "gh", "issue", "create", "--repo", repo, "--title", args.title, "--body-file", args.draft)
    except (RuntimeError, ValueError, OSError, KeyError, TypeError) as error:
        return fail(str(error))
    if result.returncode:
        return fail(f"gh issue create failed: {result.stderr.strip()}")
    lines = result.stdout.strip().splitlines()
    if not lines or not ISSUE_URL.fullmatch(lines[-1].strip()):
        return fail(f"gh did not print the new issue's link (got {result.stdout.strip()!r}); look at the repo before "
                    "posting again")
    print(lines[-1].strip())
    return 0
