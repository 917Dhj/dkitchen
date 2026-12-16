"""Check the references in a draft comment: `path:line` and `sha256` against the files they cite, and ticket
numbers, PR links, and comment links against GitHub."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys

from dkitchen import truncate

REF = re.compile(r"([\w./\-]+\.\w+):(\d+)(?:[-–](\d+))?")
SPAN = re.compile(r"`([^`\n]+)`")
NEAR = 12  # characters allowed between a reference and the name it points at
SHA = re.compile(r"sha256[\s:=`]*`?([0-9a-f]{8,64})(?:…([0-9a-f]{4,64}))?", re.I)
PATH = re.compile(r"^[\w./\-]+\.\w+$")
DEFINITION = re.compile(r"\s*(?:async\s+)?(?:def|class)\s+(\w+)")
IDENTIFIER = re.compile(r"^[A-Za-z_][\w.]{3,}$")
URL = re.compile(r"https?://\S+")
LINK = re.compile(r"https://github\.com/([\w.-]+/[\w.-]+)/(issues|pull)/(\d+)(?:#([\w-]+))?")
TICKET = re.compile(r"(?<![A-Za-z0-9_/&.-])(?:([\w.-]+/[\w.-]+)#|(?i:(PR)\s*)?#)(\d+)\b")
COMMENT_ANCHOR = re.compile(r"(issuecomment|discussion_r|pullrequestreview)-?(\d+)")
KINDS = ("file:line", "sha256", "ticket", "PR", "PR link", "ticket link", "comment link")


def github_api(path: str) -> dict | None:
    """A GitHub API record, or None when it does not exist; raises when GitHub cannot be asked."""
    from dkitchen import github

    try:
        return github.rest_get(path, ttl=0.0)
    except RuntimeError as error:
        if isinstance(error, github.RateLimitError):
            raise
        text = str(error)
        if "Not Found" in text or "HTTP 404" in text or "HTTP 410" in text:
            return None
        raise


def _comment_path(repo: str, number: int, anchor: str) -> tuple[str, str] | None:
    found = COMMENT_ANCHOR.fullmatch(anchor)
    if found is None:
        return None
    style, ident = found.groups()
    path = {"issuecomment": f"repos/{repo}/issues/comments/{ident}",
            "discussion_r": f"repos/{repo}/pulls/comments/{ident}",
            "pullrequestreview": f"repos/{repo}/pulls/{number}/reviews/{ident}"}[style]
    return style, path


class GitHub:
    """Looks up tickets, PRs, and comments once each; `api` is github_api unless a test passes another."""

    def __init__(self, repo: str | None, api=github_api, default=None) -> None:
        self.api, self.cache, self._errors, self._repo, self.default = api, {}, {}, repo, default

    @property
    def repo(self) -> str | None:
        """The repository bare #N means, looked up the first time a draft has one."""
        if self._repo is None and self.default is not None:
            self._repo, self.default = self.default(), None
        return self._repo

    def get(self, path: str) -> dict | None:
        if path in self.cache:
            return self.cache[path]
        if path in self._errors:
            raise self._errors[path]
        self.cache[path] = self.api(path)
        return self.cache[path]

    def prefetch(self, paths: list[str]) -> None:
        pending = [path for path in dict.fromkeys(paths) if path not in self.cache and path not in self._errors]
        if len(pending) <= 1:
            return

        def fetch(path: str) -> tuple[str, bool, object]:
            try:
                return path, True, self.api(path)
            except (LookupError, RuntimeError, ValueError, OSError, subprocess.SubprocessError) as error:
                return path, False, error

        with ThreadPoolExecutor(max_workers=min(4, len(pending))) as pool:
            for path, ok, value in pool.map(fetch, pending):
                if ok:
                    self.cache[path] = value
                else:
                    self._errors[path] = value

    def problem(self, kind: str, repo: str, number: int, anchor: str | None = None) -> str | None:
        """Why the reference is wrong, or None when it is right."""
        issue = self.get(f"repos/{repo}/issues/{number}")
        if issue is None:
            return f"{repo}#{number} does not exist"
        is_pr = "pull_request" in issue
        if kind in {"PR", "PR link"} and not is_pr:
            return f"{repo}#{number} is an issue, not a PR"
        if kind == "ticket link" and is_pr:
            return f"{repo}#{number} is a PR; its link is /pull/{number}"
        if anchor is None:
            return None
        resolved = _comment_path(repo, number, anchor)
        if resolved is None:
            raise LookupError(f"link anchor #{anchor} is not a comment")
        style, path = resolved
        comment = self.get(path)
        if comment is None:
            return f"comment {anchor} does not exist"
        owner = comment.get("issue_url") or comment.get("pull_request_url") or ""
        if style != "pullrequestreview" and not owner.endswith(f"/{number}"):
            return f"comment {anchor} belongs to #{owner.rsplit('/', 1)[-1]}, not #{number}"
        return None


class Source:
    """Files as saved in a git revision, or as they sit under a directory."""

    def __init__(self, ref: str, root: Path | None, repository: Path | None = None) -> None:
        """`repository` is the checkout whose revision `ref` names (default: the working directory's)."""
        self.ref, self.root = ref, root
        self.git = ["git", *(["-C", str(repository)] if repository else [])]
        command = ["git", "-C", str(root), "ls-files"] if root else [*self.git, "ls-tree", "-r", "--name-only", ref]
        listing = subprocess.run(command, capture_output=True, text=True)
        self.names = listing.stdout.split("\n") if listing.returncode == 0 else []
        self._bytes_cache: dict[str, bytes] = {}
        self._lines_cache: dict[str, list[str]] = {}
        self._batch: subprocess.Popen[bytes] | None = None

    def close(self) -> None:
        proc, self._batch = self._batch, None
        if proc is None:
            return
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
        try:
            proc.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            proc.kill()
            try:
                proc.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                pass

    def __enter__(self) -> Source:
        return self

    def __exit__(self, *args) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    def resolve(self, name: str) -> str | None:
        """The one tracked path that is `name` or ends with `/name`; None when absent or ambiguous."""
        if self.root and (self.root / name).is_file() or name in self.names:
            return name
        matches = [n for n in self.names if n.endswith("/" + name)]
        return matches[0] if len(matches) == 1 else None

    def _read_batch(self, spec: str) -> bytes | None:
        if self._batch is None or self._batch.poll() is not None:
            self.close()
            try:
                self._batch = subprocess.Popen(
                    [*self.git, "cat-file", "--batch"],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                )
            except OSError:
                return None
        proc = self._batch
        assert proc.stdin is not None and proc.stdout is not None
        try:
            proc.stdin.write(f"{spec}\n".encode("utf-8"))
            proc.stdin.flush()
            header = proc.stdout.readline()
        except OSError:
            self.close()
            return None
        if not header:
            self.close()
            return None
        line = header.rstrip(b"\r\n")
        if line.endswith(b" missing"):
            raise subprocess.CalledProcessError(
                128, [*self.git, "cat-file", "--batch"], stderr=line.decode("utf-8", "replace")
            )
        parts = line.split(b" ")
        if len(parts) != 3 or parts[1] not in (b"blob", b"tree", b"commit", b"tag") or not parts[2].isdigit():
            self.close()
            return None
        obj_type, size = parts[1], int(parts[2])
        try:
            data = proc.stdout.read(size)
            trailing = proc.stdout.read(1)
        except OSError:
            self.close()
            return None
        if len(data) != size or trailing != b"\n":
            self.close()
            return None
        if obj_type != b"blob":
            return None
        return data

    def read(self, path: str) -> bytes:
        cached = self._bytes_cache.get(path)
        if cached is not None:
            return cached
        if self.root:
            data = (self.root / path).read_bytes()
        else:
            spec = f"{self.ref}:{path}"
            data = self._read_batch(spec) if "\n" not in spec and "\r" not in spec else None
            if data is None:
                data = subprocess.run([*self.git, "show", spec], capture_output=True, check=True).stdout
        self._bytes_cache[path] = data
        return data

    def lines(self, path: str) -> list[str]:
        cached = self._lines_cache.get(path)
        if cached is None:
            cached = self.read(path).decode("utf-8", "replace").splitlines()
            self._lines_cache[path] = cached
        return cached


def names_by_reference(line: str, spans: list[re.Match[str]]) -> dict[int, list[str]]:
    """Identifiers keyed by the index of the reference span they belong to: the reference just before the
    name ("`f.py:9` holds `name`"), else the one just after it, with at most NEAR characters between."""
    def is_reference(index: int) -> bool:
        return 0 <= index < len(spans) and bool(REF.fullmatch(spans[index].group(1)))

    names: dict[int, list[str]] = {}
    for index, span in enumerate(spans):
        if not IDENTIFIER.match(span.group(1)) or PATH.match(span.group(1)):
            continue
        before = is_reference(index - 1) and len(line[spans[index - 1].end():span.start()]) <= NEAR
        after = is_reference(index + 1) and len(line[span.end():spans[index + 1].start()]) <= NEAR
        if before or after:
            names.setdefault(index - 1 if before else index + 1, []).append(span.group(1))
    return names


def enclosing_definition(lines: list[str], start: int) -> str | None:
    """Name of the nearest `def` or `class` at or above the 1-based line `start`."""
    for text in reversed(lines[:start]):
        match = DEFINITION.match(text)
        if match:
            return match.group(1)
    return None


def bare_references(line: str, spans: list[re.Match[str]]) -> list[re.Match[str]]:
    """`path:line` references written outside backticks and outside links."""
    covered = [(m.start(), m.end()) for m in [*spans, *URL.finditer(line)]]
    return [m for m in REF.finditer(line)
            if not any(start <= m.start() < end for start, end in covered)
            and (m.start() == 0 or not re.match(r"[\w./\-]", line[m.start() - 1]))]


def _github_references(line: str) -> list[tuple[str, str | None, int, str | None, str]]:
    references = []
    for match in LINK.finditer(line):
        repo, place, ticket, anchor = match.groups()
        kind = "comment link" if anchor else ("PR link" if place == "pull" else "ticket link")
        references.append((kind, repo, int(ticket), anchor, match.group(0)))
    masked = URL.sub(lambda m: " " * len(m.group(0)), line)
    for match in TICKET.finditer(masked):
        repo, pr, ticket = match.groups()
        references.append(("PR" if pr else "ticket", repo, int(ticket), None, match.group(0)))
    return references


def check_github(number: int, line: str, github: GitHub | None, counts: dict[str, int],
                 findings: list[str], notes: list[str]) -> int:
    """Check the line's ticket numbers, PR numbers, and GitHub links; return how many were checked."""
    references = _github_references(line)
    checked = 0
    for kind, repo, ticket, anchor, text in references:
        repo = repo or (github.repo if github else None)
        if github is None or repo is None:
            reason = "GitHub checks are off (--offline)" if github is None else "cannot tell the repository"
            notes.append(f"line {number} {kind} {text}: not checked ({reason})")
            continue
        try:
            problem = github.problem(kind, repo, ticket, anchor)
        except (LookupError, RuntimeError, ValueError, OSError, subprocess.SubprocessError) as error:
            notes.append(f"line {number} {kind} {text}: not checked ({truncate(' '.join(str(error).split()), 120)})")
            continue
        checked += 1
        counts[kind] = counts.get(kind, 0) + 1
        if problem:
            findings.append(f"line {number} {kind} {text}: {problem}")
    return checked


def check(draft: str, source: Source, tolerance: int, github: GitHub | None = None,
          counts: dict[str, int] | None = None) -> tuple[list[str], list[str], int]:
    """Findings (wrong), notes (could not be checked), and how many references were checked; counts, when
    given, collects the checked references by kind. Without github, ticket and link references are not read."""
    findings, notes, checked = [], [], 0
    counts = {} if counts is None else counts
    raw_lines = draft.split("\n")
    if isinstance(github, GitHub):
        paths: list[str] = []
        for line in raw_lines:
            for _, ref_repo, ticket, anchor, _ in _github_references(line):
                resolved_repo = ref_repo or github.repo
                if resolved_repo is None:
                    continue
                paths.append(f"repos/{resolved_repo}/issues/{ticket}")
                if anchor is not None:
                    comment = _comment_path(resolved_repo, ticket, anchor)
                    if comment is not None:
                        paths.append(comment[1])
        github.prefetch(paths)
    try:
        for number, line in enumerate(raw_lines, 1):
            spans = list(SPAN.finditer(line))
            names = names_by_reference(line, spans)
            located = [(index, REF.fullmatch(span.group(1))) for index, span in enumerate(spans)]
            located += [(None, match) for match in bare_references(line, spans)]
            for index, match in located:
                if not match:
                    continue
                name, first, last = match.groups()
                path = source.resolve(name)
                if path is None:
                    notes.append(f"line {number} `{name}:{first}`: no such file, or several files share the name; not checked")
                    continue
                checked += 1
                counts["file:line"] = counts.get("file:line", 0) + 1
                lines = source.lines(path)
                start, end = int(first), int(last or first)
                if not 1 <= start <= end <= len(lines):
                    findings.append(f"line {number} `{name}:{first}`: beyond the end of the file ({len(lines)} lines)")
                    continue
                window = "\n".join(lines[max(start - 1 - tolerance, 0):end + tolerance])
                findings.extend(f"line {number} `{name}:{first}`: `{word}` is not on the cited line, which reads "
                                f"{truncate(lines[start - 1].strip(), 80)!r}"
                                for word in names.get(index, [])
                                if word not in window and word != enclosing_definition(lines, start))
            for match in SHA.finditer(line):
                cited = [p for p in (m.group(1) for m in spans if m.end() <= match.start()) if PATH.match(p)]
                path = source.resolve(cited[-1]) if cited else None
                if path is None:
                    notes.append(f"line {number} sha256 `{match.group(1)}`: no file path found before it; not checked "
                                 "(add --root for files outside git)")
                    continue
                checked += 1
                counts["sha256"] = counts.get("sha256", 0) + 1
                digest = hashlib.sha256(source.read(path)).hexdigest()
                prefix, suffix = match.group(1).lower(), (match.group(2) or "").lower()
                if not digest.startswith(prefix) or not digest.endswith(suffix):
                    findings.append(f"line {number} `{path}` has sha256 {digest[:8]}…{digest[-4:]}, the draft says {match.group(0)}")
            checked += check_github(number, line, github, counts, findings, notes)
    finally:
        if isinstance(github, GitHub):
            github._errors.clear()
        close = getattr(source, "close", None)
        if close is not None:
            close()
    return findings, notes, checked


def code_repository() -> Path | None:
    """The code repo checkout that `file:line` references point into, when the kitchen lives apart from it."""
    from dkitchen import config

    try:
        settings = config.load()
    except (ValueError, OSError, subprocess.SubprocessError):
        return None
    if not settings.split or settings.root != config.repository_root():
        return None  # in the code repo's own checkouts, its revisions are the working directory's
    if settings.code_root is None:
        raise ValueError(f"references point into {settings.code}, whose checkout is not linked on this machine; "
                         "run `ding kitchen link`, or pass --root")
    return settings.code_root


def default_repository() -> str | None:
    try:
        from dkitchen import config
        return config.load().repository()
    except (ValueError, OSError, subprocess.SubprocessError):
        return None


def report(path: str, args, source: Source, github: GitHub | None, many: bool, emit_json: bool = True) -> int:
    """Check one draft and report it on stderr (and as a JSON line on stdout); 1 when something is wrong, 2 when
    the draft cannot be read. With several drafts every line names its file."""
    label = f"{path}: " if many else ""
    counts: dict[str, int] = {}
    try:
        findings, notes, checked = check(Path(path).read_text(encoding="utf-8"), source, args.tolerance, github, counts)
    except (OSError, subprocess.CalledProcessError) as error:
        print(f"ding: {error}", file=sys.stderr)
        return 2
    for line in findings:
        print(f"wrong: {label}{line}", file=sys.stderr)
    for line in notes:
        print(f"not checked: {label}{line}", file=sys.stderr)
    kinds = ", ".join(f"{counts[kind]} {kind}" for kind in KINDS if counts.get(kind)) or "none"
    print(f"{label}checked {checked} references ({kinds}): {len(findings)} wrong, {len(notes)} not checked", file=sys.stderr)
    if emit_json:
        print(json.dumps({**({"draft": path} if many else {}), "checked": checked, "findings": len(findings),
                          "unchecked": len(notes), "by_kind": counts, "wrong": findings, "not_checked": notes},
                         ensure_ascii=False))
    return int(bool(findings))


def check_refs(args, emit_json: bool = True) -> int:
    """Report each draft in turn; 0 when none has a wrong reference, 1 when one does, 2 when one cannot be read."""
    drafts = [args.draft] if isinstance(args.draft, (str, Path)) else list(args.draft)
    github = None if getattr(args, "offline", False) else GitHub(getattr(args, "repo", None), default=default_repository)
    try:
        source = Source(args.ref, args.root, None if args.root else code_repository())
    except (OSError, ValueError) as error:
        print(f"ding: {error}", file=sys.stderr)
        return 2
    with source:
        return max(report(path, args, source, github, len(drafts) > 1, emit_json) for path in drafts)
