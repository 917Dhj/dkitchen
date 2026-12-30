"""Per-repo kitchen vocabulary, read from .dkitchen.toml at the repository root.

Every key is optional. The defaults match the English templates in kitchen/:

    repo = "owner/name"                  # the kitchen repo, holding the tickets; default: the repository gh sees here
    # code = "owner/code"               # the code repo, when the kitchen lives in a repo of its own; needs repo.
    #                                   # Each machine links the two with `ding kitchen link CODE_CHECKOUT`.
    # code_repositories = ["owner/lib"] # other code repos using these tickets, linked on each machine
    # shared = false                    # true when other people work in the code repo; needs a separate code repo

    [roles]
    orchestrator = "Orchestrator"
    designer = "Designer"
    verifier = "Verifier"
    executor = "Executor"
    user = "User"
    separator = ": "                     # written after a role name to sign a comment, e.g. "：" in Chinese

    # [roles.aliases]
    # "Training designer" = ["Training"]  # optional equivalent role names

    [status]
    fields = ["Status", "Waiting on", "Key numbers", "Next"]   # first: the state; second: who it waits on
    in_progress = "in progress"
    waiting_on_design = "waiting on design"
    # paused = "paused"                 # optional; absent means no paused status word
    # close_ok = "OK to close"          # optional; a designer comment holding it clears its ticket for closing
    blocked = "blocked"
    done = "done"
    none = "none"                        # a Waiting on value naming nobody

    [labels]
    prefix = "status:"
    awaiting_user = "status:awaiting-user"

    [log]
    issue = 1                            # the pinned orchestrator log ticket
    pending = "Waiting for the user"

    [night]
    heading = "Orchestrator: user decision (night orders"
    closed = "Orchestrator: night orders closed"

    [sessions]
    name = "【#{issue}】{name}"           # `ding new --issue N --name NAME`; also {repo}
    parent = "Parent: #{parent}"         # first line of a sub-ticket opened by `ding new --parent N`

    [relay]
    superseding = "New decision; it replaces earlier relays not yet carried out."   # first line of a default relay

    [rule]                               # `ding rule`: the designer's reply opens with the designer's signature,
    # signatures = ["Designer: ", "Training designer: "]  # default: designer + separator
    type_label = "Type"                  # then a line `<type_label><separator><one of types>`
    types = ["actionable", "proposal, awaiting user", "record"]
    notify = "#{ticket} answered, see the ticket {url}"   # message `--notify` sends; also {first_line}
    # notify_types = ["actionable"]     # types that tell '#N' without --notify; default: the first type; [] for none

    [executor]
    default = "codex"                    # `ding new` dispatches to this kind: "codex", "claude", or "agy"; --executor overrides
    via = "auto"                         # auto follows the calling role, or pin "native" or "orca". --via overrides.
    agy_model = ""                       # optional model ID for `agy` executors (e.g. "gemini-4-neon-high")
    agy_project = ""                     # optional Antigravity Desktop projectId (default: $ANTIGRAVITY_PROJECT_ID)
    agy_fallback = "tmux"                # outside Antigravity Desktop SSH: "tmux" (auto launch agy CLI) or "print"

    [launch]                             # `ding launch`
    require = []                         # flags it must be given: "progress", "expect_hours"; [] requires none

    [watch]
    idle_minutes = 45                    # 0 disables idle-executor wakes
    design_answer_minutes = 30           # 0 disables unanswered-role and PR backstops
    unrouted_wait_minutes = 30           # 0 disables unknown-role wait reminders
    executor_listener_minutes = 30       # 0 disables wakes for a Claude Code executor without `ding inbox --wait`
    stale_minutes = 30                   # 0 disables wakes for a `ding launch --progress` job whose progress stopped moving
    overrun_factor = 1.5                 # wake once a `ding launch --expect-hours H` job runs past factor x H; 0 disables
    handoff = ["hand to "]               # written right before a role name to hand it work, e.g. ["交"]
    design_line = "Design:"              # a ticket body line naming the designer that owns it, e.g. "设计："
    depends_line = "Depends on:"         # a ticket body line naming the tickets that must close first, e.g. "依赖："
    # commands = [{ run = "python scripts/idle_cards.py", every_minutes = 10, for = "Orchestrator" }]

    [merge]
    required_checks = []                # e.g. ["ci"]; only success permits merging
    review_check = ""                   # e.g. "review": the commit status `ding review` writes and `ding merge` requires
    review_pass = "Reviewed {sha}: pass"                                 # first line of a passing review
    review_changes = "Reviewed {sha}: changes requested, see below"      # first line of a failing review
    refresh = ""                        # e.g. "scripts/refresh_checks.sh {pr} {tip}": run before merging; nonzero refuses
    hold_label = "hold-merge"           # PR or linked ticket label that blocks `ding merge` (empty string disables)
    # by = "orchestrator"               # who merges PRs: "orchestrator" (`ding merge`) or "team" (`ding merge` refuses);
    #                                   # default: "team" in a shared code repo, else "orchestrator"

    [outbound]                           # `ding pr` and `ding code-issue`, which write into the code repo
    user_decision = "user decision"     # what follows a role's signature on the first line of a user decision,
                                        # e.g. "Orchestrator: user decision"; `--approval` must link one

    [review]                             # `ding review --ticket N`: a verdict on a ticket's run stage
    verdict_pass = "Verdict: pass"                    # line 2 of a passing verdict, after the verifier's line 1
    verdict_changes = "Verdict: changes requested"    # line 2 of a failing one; it wakes the orchestrator and design
    notify = "#{ticket} {verdict}, see the ticket {url}"   # message to the ticket's executor; also {first_line}

    [check]                              # `ding check` and `ding map`; absent means no repo checks
    library = ["src/name"]               # areas: repo paths for each kind; see `ding check --help`
    tools = []
    experiments = []
    tests = ["tests"]
    docs = ["docs"]
    outputs = []
    assets = []
    vendor = []
    root_files = []                      # top-level files allowed beyond the usual README, LICENSE, pyproject.toml, ...
    ruff = true                          # run `ruff check` and `ruff format --check` on the whole tree
    imports = true                       # run `lint-imports` with the contracts in pyproject.toml
    commands = []                        # the repo's own checks, e.g. [["python", "scripts/check_gpu_ids.py"]]
    rules = ""                           # printed after "rules in" when a check fails; default docs/agents/code.md
    # A code repo can carry these same keys in its own pyproject.toml [tool.dkitchen.check]; that table wins.

    [build]                              # notes the build skills keep for each other; `ding` skips this table

    [storage]                            # `ding close` storage lifecycle settings
    scratch_root = ""                    # optional absolute directory holding <owner>/<repo>/<N> scratch dirs for cleanup manifest (never auto-deleted)
    ignore_dirty = []                    # optional extra untracked paths/globs treated as disposable in dirty worktrees
    retention_file = ""                  # optional retention manifest path; warns and skips scratch on `until: "#N"` or path references
"""
from __future__ import annotations

from dataclasses import dataclass, field, fields as dataclass_fields, replace
from pathlib import Path
import math
import os
import re
import shlex
import string
import subprocess
import sys
import unicodedata

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

from dkitchen import ding, kitchens

FILE = ".dkitchen.toml"
RENAME_WARNED: set[Path] = set()  # files already warned about [stations] in this process
BOTH_WARNED: set[Path] = set()  # checkouts already warned that the registry overrides their own .dkitchen.toml


def state_root() -> Path:
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "ding"


@dataclass(frozen=True)
class Roles:
    orchestrator: str = "Orchestrator"
    designer: str = "Designer"
    verifier: str = "Verifier"
    executor: str = "Executor"
    user: str = "User"
    separator: str = ": "
    aliases: dict[str, tuple[str, ...]] = field(default_factory=dict)

    def signature(self, name: str) -> str:
        return f"{name}{self.separator}"


@dataclass(frozen=True)
class Status:
    fields: tuple[str, ...] = ding.status_fields(ding.STATUS_FIELDS)
    in_progress: str = "in progress"
    waiting_on_design: str = "waiting on design"
    paused: str | None = None
    close_ok: str | None = None
    blocked: str = "blocked"
    done: str = "done"
    none: str = "none"


@dataclass(frozen=True)
class Labels:
    prefix: str = "status:"
    awaiting_user: str = "status:awaiting-user"


@dataclass(frozen=True)
class Log:
    issue: int | None = None
    pending: str = "Waiting for the user"


@dataclass(frozen=True)
class Night:
    heading: str = "Orchestrator: user decision (night orders"
    closed: str = "Orchestrator: night orders closed"


@dataclass(frozen=True)
class Sessions:
    name: str = "【#{issue}】{name}"
    parent: str = "Parent: #{parent}"

    def session_name(self, *, issue: int, name: str, repo: str) -> str:
        return self.name.format(issue=issue, name=name, repo=repo)

    def issue_number(self, name: str, repo: str = "") -> int | None:
        """The ticket encoded by the template, or None when it cannot be recovered reliably."""
        pattern, captured, previous = "", set(), None
        for literal, field, spec, _ in string.Formatter().parse(self.name):
            pattern += re.escape(literal)
            if field is None:
                continue
            if not literal and {previous, field} == {"issue", "name"}:
                return None
            if field == "repo":
                pattern += re.escape(format(repo, spec))
            elif field in captured:
                pattern += f"(?P={field})"
            else:
                pattern += f"(?P<{field}>{' *[0-9]+ *' if field == 'issue' else '.*?'})"
                captured.add(field)
            previous = field
        match = re.fullmatch(pattern, name, flags=re.DOTALL)
        if match is None or "issue" not in captured:
            return None
        number = int(match["issue"])
        if number <= 0 or self.session_name(issue=number, name=match.groupdict().get("name", ""), repo=repo) != name:
            return None
        return number


@dataclass(frozen=True)
class Relay:
    superseding: str = "New decision; it replaces earlier relays not yet carried out."


@dataclass(frozen=True)
class Rule:
    type_label: str = "Type"
    types: tuple[str, ...] = ("actionable", "proposal, awaiting user", "record")
    notify: str = "#{ticket} answered, see the ticket {url}"
    signatures: tuple[str, ...] = ()
    notify_types: tuple[str, ...] | None = None

    @property
    def default_notify_types(self) -> tuple[str, ...]:
        """Types whose ruling tells the ticket's executor when `ding rule` gets neither --notify nor --no-notify."""
        return self.types[:1] if self.notify_types is None else self.notify_types


@dataclass(frozen=True)
class Launch:
    preflight: tuple[str, ...] = ()
    preflight_timeout: float = 300
    keep_days: float = 14
    require: tuple[str, ...] = ()


LAUNCH_REQUIRE = ("progress", "expect_hours")


@dataclass(frozen=True)
class Executor:
    default: str = "codex"
    agy_model: str = ""
    agy_project: str = ""
    agy_fallback: str = "tmux"
    via: str = "auto"


EXECUTOR_KINDS = ("codex", "claude", "agy")
EXECUTOR_ROUTES = ("auto", "native", "orca")
AGY_FALLBACKS = ("tmux", "print")


@dataclass(frozen=True)
class WatchCommand:
    run: str
    every_minutes: float
    role: str | None = None              # the role it wakes (`for`); None: the orchestrator


@dataclass(frozen=True)
class Watch:
    idle_minutes: float = 45
    design_answer_minutes: float = 30
    unrouted_wait_minutes: float = 30
    executor_listener_minutes: float = 30
    stale_minutes: float = 30
    overrun_factor: float = 1.5
    handoff: tuple[str, ...] = ("hand to ",)
    design_line: str = "Design:"
    depends_line: str = "Depends on:"
    commands: tuple[WatchCommand, ...] = ()


@dataclass(frozen=True)
class Merge:
    required_checks: tuple[str, ...] = ()
    review_check: str = ""
    review_pass: str = "Reviewed {sha}: pass"
    review_changes: str = "Reviewed {sha}: changes requested, see below"
    refresh: str = ""
    hold_label: str = "hold-merge"
    by: str | None = None

    def refresh_argv(self, pr: int, sha: str, tip: str) -> list[str]:
        """The refresh command as argv, with {pr}, {sha} and {tip} substituted in each word."""
        return [word.replace("{pr}", str(pr)).replace("{sha}", sha).replace("{tip}", tip)
                for word in shlex.split(self.refresh)]


MERGE_BY = ("orchestrator", "team")


@dataclass(frozen=True)
class Outbound:
    user_decision: str = "user decision"


@dataclass(frozen=True)
class Storage:
    scratch_root: str = ""
    ignore_dirty: tuple[str, ...] = ()
    retention_file: str = ""


def validate_scratch_root(raw: str) -> Path:
    """Validate a non-empty `[storage] scratch_root` and return its normalized absolute Path."""
    if raw.startswith("~"):
        raise ValueError(f"{FILE}: [storage] scratch_root must be an absolute path, not a `~` path: {raw!r}")
    if "$HOME" in raw or "${HOME}" in raw:
        raise ValueError(f"{FILE}: [storage] scratch_root must be an absolute path, not `$HOME`: {raw!r}")
    path = Path(raw)
    if not path.is_absolute():
        raise ValueError(f"{FILE}: [storage] scratch_root must be an absolute path: {raw!r}")
    if ".." in path.parts:
        raise ValueError(f"{FILE}: [storage] scratch_root must not contain `..`: {raw!r}")
    norm = Path(os.path.normpath(raw))
    if norm == Path(norm.anchor):
        raise ValueError(f"{FILE}: [storage] scratch_root cannot be the filesystem root '/'")
    try:
        home_raw = Path(os.path.normpath(str(Path.home())))
        home_resolved = Path.home().resolve()
    except RuntimeError:
        home_raw = home_resolved = None
    if home_raw is not None and norm in {home_raw, home_resolved}:
        raise ValueError(f"{FILE}: [storage] scratch_root cannot be the home directory: {raw!r}")
    try:
        resolved = path.resolve()
    except OSError:
        resolved = norm
    if resolved == Path(resolved.anchor):
        raise ValueError(f"{FILE}: [storage] scratch_root cannot resolve to the filesystem root '/'")
    if home_resolved is not None and resolved == home_resolved:
        raise ValueError(f"{FILE}: [storage] scratch_root cannot resolve to the home directory: {raw!r}")
    return norm


@dataclass(frozen=True)
class Review:
    verdict_pass: str = "Verdict: pass"
    verdict_changes: str = "Verdict: changes requested"
    notify: str = "#{ticket} {verdict}, see the ticket {url}"

    def verdict(self, word: str) -> str:
        """The verdict line for `pass` or `changes`."""
        return self.verdict_pass if word == "pass" else self.verdict_changes


AREAS = ("library", "tools", "experiments", "tests", "docs", "outputs", "assets", "vendor")


@dataclass(frozen=True)
class Check:
    """Repo checks: each area kind maps to the repo paths that hold that kind of thing."""
    library: tuple[str, ...] = ()
    tools: tuple[str, ...] = ()
    experiments: tuple[str, ...] = ()
    tests: tuple[str, ...] = ()
    docs: tuple[str, ...] = ()
    outputs: tuple[str, ...] = ()
    assets: tuple[str, ...] = ()
    vendor: tuple[str, ...] = ()
    root_files: tuple[str, ...] = ()
    ruff: bool = True
    imports: bool = True
    commands: tuple[tuple[str, ...], ...] = ()
    rules: str = ""
    rule_bytes_total: int = 0
    rule_bytes_file: int = 0

    def areas(self) -> dict[str, str]:
        """Each area path and its kind."""
        return {path: kind for kind in AREAS for path in getattr(self, kind)}


def check_section(values: object, file: str = FILE, table: str = "[check]") -> Check:
    if not isinstance(values, dict):
        raise ValueError(f"{file}: {table} must be a table")
    known = {field.name for field in dataclass_fields(Check)}
    unknown = sorted(set(values) - known)
    if unknown:
        raise ValueError(f"{file}: unknown keys in {table}: {', '.join(unknown)}")
    settings = {}
    seen: dict[str, str] = {}
    for key, value in values.items():
        if key in AREAS or key == "root_files":
            if not isinstance(value, list) or not all(isinstance(item, str) and item.strip() for item in value):
                raise ValueError(f"{file}: {table} {key} must be a list of repo paths")
            paths = tuple(item.strip().strip("/") for item in value)
            for path in paths:
                parts = path.split("/")
                if (path.startswith(".") and key in AREAS) or ".." in parts or "" in parts or path.startswith("~"):
                    raise ValueError(f"{file}: {table} {key}: {path!r} must be a relative path inside the repo")
                if key == "root_files" and len(parts) > 1:
                    raise ValueError(f"{file}: {table} root_files: {path!r} must be a top-level file name")
                if key in AREAS:
                    if path in seen:
                        raise ValueError(f"{file}: {table} {path!r} is in both {seen[path]} and {key}")
                    seen[path] = key
            settings[key] = paths
        elif key == "rules":
            if not isinstance(value, str):
                raise ValueError(f"{file}: {table} rules must be a string: the path or URL of the rules")
            settings[key] = value.strip()
        elif key in {"rule_bytes_total", "rule_bytes_file"}:
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise ValueError(f"{file}: {table} {key} must be a non-negative whole number of bytes (0 = off)")
            settings[key] = value
        elif key in {"ruff", "imports"}:
            if not isinstance(value, bool):
                raise ValueError(f"{file}: {table} {key} must be true or false")
            settings[key] = value
        else:
            if (not isinstance(value, list) or not all(
                    isinstance(argv, list) and argv and all(isinstance(item, str) and item for item in argv)
                    and argv[0].strip() for argv in value)):
                raise ValueError(f"{file}: {table} commands must be a list of nonempty argv lists")
            settings[key] = tuple(tuple(argv) for argv in value)
    if not seen:
        raise ValueError(f"{file}: {table} names no area; give at least one of {', '.join(AREAS)}")
    return Check(**settings)


SESSION_FIELDS = ("issue", "name", "repo")


def session_template(value: object) -> str:
    """A session name template using only SESSION_FIELDS, checked when the config is read."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{FILE}: [sessions] name must be a nonempty string")
    allowed = ", ".join(f"{{{field}}}" for field in SESSION_FIELDS)
    try:
        for _, field, spec, conversion in string.Formatter().parse(value):
            if field is None:
                continue
            if field not in SESSION_FIELDS:
                raise ValueError(f"{FILE}: [sessions] name uses {{{field}}}; use only {allowed}")
            if conversion or "{" in spec:
                raise ValueError(f"{FILE}: [sessions] name: write {{{field}}} without a conversion or nested field")
        Sessions(value).session_name(issue=1, name="name", repo="owner/name")
    except ValueError as exc:
        if str(exc).startswith(FILE):
            raise
        raise ValueError(f"{FILE}: [sessions] name is not a valid template: {exc}") from exc
    return value


@dataclass(frozen=True)
class Config:
    root: Path                           # the kitchen's checkout: where .dkitchen.toml and the house rules live
    repo: str | None = None              # the kitchen repo, which holds the tickets
    code: str | None = None              # the code repo, when it is not the kitchen repo
    shared: bool = False                 # whether other people also work in and merge into the code repo
    code_root: Path | None = None        # the code repo's main checkout on this machine, from the registry
    roles: Roles = Roles()
    status: Status = Status()
    labels: Labels = Labels()
    log: Log = Log()
    night: Night = Night()
    sessions: Sessions = Sessions()
    relay: Relay = Relay()
    rule: Rule = Rule()
    launch: Launch = Launch()
    executor: Executor = Executor()
    watch: Watch = Watch()
    merge: Merge = Merge()
    review: Review = Review()
    outbound: Outbound = Outbound()
    storage: Storage = Storage()
    check: Check | None = None
    code_repositories: tuple[str, ...] = ()  # primary first, empty for a single code repo
    code_roots: tuple[tuple[str, Path], ...] = ()  # machine-local links for the whole kitchen

    @property
    def designer_signatures(self) -> tuple[str, ...]:
        return self.rule.signatures or (self.roles.signature(self.roles.designer),)

    @property
    def split(self) -> bool:
        """Whether the selected code repo differs from the ticket repo."""
        return self.code is not None and self.code != self.repo

    def code_configs(self) -> tuple[Config, ...]:
        """One view per code repo, always in declaration order regardless of the caller's checkout."""
        if not self.code_repositories:
            return (self,)
        roots = dict(self.code_roots)
        return tuple(replace(self, code=None if name == self.repo else name, code_root=roots.get(name))
                     for name in self.code_repositories)

    def for_code(self, repo: str) -> Config:
        """Select a member for repo-specific policy. Unrelated repos keep their existing cross-repo rules."""
        if not self.code_repositories:
            return self
        return next((view for view in self.code_configs() if view.code_repo().lower() == repo.lower()), self)

    @property
    def merger(self) -> str:
        """Who merges PRs: [merge] by, else the team in a shared code repo and the orchestrator otherwise."""
        return self.merge.by or ("team" if self.shared else "orchestrator")

    def code_repo(self) -> str:
        """The repo the work lands in, as commits and PRs."""
        return self.code or self.kitchen_repo()

    def repository(self) -> str:
        """The kitchen repo; kept for callers that predate the split."""
        return self.kitchen_repo()

    def kitchen_repo(self) -> str:
        """The repo holding the tickets: the configured one, or the one gh sees from the kitchen's checkout."""
        if self.repo:
            return self.repo
        result = subprocess.run(["gh", "repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner"],
                                cwd=self.root, capture_output=True, text=True, timeout=60)
        repo = result.stdout.strip()
        if result.returncode or not repo:
            raise ValueError(f"cannot tell the GitHub repository; set repo in {FILE}: {result.stderr.strip()}")
        return repo


def section(cls, values: object, name: str):
    if not isinstance(values, dict):
        raise ValueError(f"{FILE}: [{name}] must be a table")
    known = {field.name: field for field in dataclass_fields(cls)}
    unknown = sorted(set(values) - set(known))
    if unknown:
        raise ValueError(f"{FILE}: unknown keys in [{name}]: {', '.join(unknown)}")
    result = cls()
    for key, value in values.items():
        default = getattr(result, key)
        if key in {"fields", "types", "signatures"}:
            if not isinstance(value, list) or not value or not all(isinstance(item, str) and item.strip() for item in value):
                kind = {"fields": "field names", "types": "words", "signatures": "signatures"}[key]
                raise ValueError(f"{FILE}: [{name}] {key} must be a nonempty list of {kind}")
            value = tuple(value) if key == "signatures" else tuple(item.strip() for item in value)
        elif key == "notify_types":
            if not isinstance(value, list) or not all(isinstance(item, str) and item.strip() for item in value):
                raise ValueError(f"{FILE}: [rule] notify_types must be a list of types (it may be empty)")
            value = tuple(item.strip() for item in value)
        elif key == "required_checks":
            if (not isinstance(value, list)
                    or not all(isinstance(item, str) and item.strip() for item in value)):
                raise ValueError(f"{FILE}: [merge] required_checks must be a list of nonempty check names")
            value = tuple(value)
        elif key == "review_check":
            if not isinstance(value, str) or (value and not value.strip()):
                raise ValueError(f"{FILE}: [merge] review_check must be a check name or an empty string")
        elif key == "hold_label":
            if not isinstance(value, str) or "\n" in value or "\r" in value:
                raise ValueError(f"{FILE}: [merge] hold_label must be a single-line label name or empty string")
            value = value.strip()
        elif key == "refresh":
            try:
                words = shlex.split(value) if isinstance(value, str) and "\n" not in value and "\r" not in value else []
            except ValueError:
                words = []
            if not isinstance(value, str) or (value and not words):
                raise ValueError(f"{FILE}: [merge] refresh must be one command line or an empty string")
        elif key == "handoff":
            if not isinstance(value, list) or not value or not all(isinstance(item, str) and item.strip() for item in value):
                raise ValueError(f"{FILE}: [watch] handoff must be a nonempty list of nonempty words")
            value = tuple(value)
        elif key == "close_ok":
            if not isinstance(value, str) or not value.strip() or "\n" in value or "\r" in value:
                raise ValueError(f"{FILE}: [status] close_ok must be one nonempty line")
            value = value.strip()
        elif key == "commands":
            value = watch_commands(value)
        elif key in {"design_line", "depends_line"}:
            if not isinstance(value, str) or not value.strip() or "\n" in value or "\r" in value:
                raise ValueError(f"{FILE}: [watch] {key} must be one nonempty line")
        elif key in {"review_pass", "review_changes"}:
            if (not isinstance(value, str) or value.count("{sha}") != 1 or "\n" in value or "\r" in value
                    or not value.replace("{sha}", "").strip()):
                raise ValueError(f"{FILE}: [merge] {key} must be one line holding {{sha}} once")
        elif key == "preflight":
            if (not isinstance(value, list) or not value
                    or not all(isinstance(item, str) and "\0" not in item for item in value)
                    or not value[0].strip()):
                raise ValueError(f"{FILE}: [launch] preflight must be a nonempty argv list with a nonempty executable")
            value = tuple(value)
        elif key == "preflight_timeout":
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or not math.isfinite(value) or value <= 0):
                raise ValueError(f"{FILE}: [launch] preflight_timeout must be a positive finite number of seconds")
        elif key == "require":
            if not isinstance(value, list) or not all(isinstance(item, str) and item in LAUNCH_REQUIRE for item in value):
                raise ValueError(f"{FILE}: [launch] require must be a list holding only "
                                 + " and ".join(f'"{item}"' for item in LAUNCH_REQUIRE))
            value = tuple(value)
        elif key == "keep_days":
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or not math.isfinite(value) or value < 0):
                raise ValueError(f"{FILE}: [launch] keep_days must be a nonnegative finite number of days")
        elif key in {"idle_minutes", "design_answer_minutes", "unrouted_wait_minutes", "executor_listener_minutes",
                     "stale_minutes"}:
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or not math.isfinite(value) or value < 0):
                raise ValueError(f"{FILE}: [watch] {key} must be a nonnegative finite number of minutes")
        elif key == "overrun_factor":
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or not math.isfinite(value) or value < 0 or 0 < value < 1):
                raise ValueError(f"{FILE}: [watch] overrun_factor must be 0 (off) or a finite number of at least 1")
        elif key == "aliases":
            if (not isinstance(value, dict) or any(
                    not isinstance(role, str) or not role.strip()
                    or not isinstance(aliases, list) or not aliases
                    or not all(isinstance(alias, str) and alias.strip() for alias in aliases)
                    for role, aliases in value.items())):
                raise ValueError(f"{FILE}: [roles.aliases] must map role names to nonempty lists of names")
            value = {role.strip(): tuple(alias.strip() for alias in aliases) for role, aliases in value.items()}
        elif key == "notify":
            needed = ("{url}", "{verdict}") if cls is Review else ("{url}",)
            if not isinstance(value, str) or not all(field in value for field in needed):
                raise ValueError(f"{FILE}: [{name}] notify must be a string holding {' and '.join(needed)}")
            try:
                value.format(ticket=1, url="u", first_line="l", verdict="v")
            except (ValueError, KeyError, IndexError) as exc:
                raise ValueError(f"{FILE}: [{name}] notify is not a valid template: {exc}") from exc
        elif key in {"verdict_pass", "verdict_changes"}:
            if not isinstance(value, str) or not value.strip() or "\n" in value or "\r" in value:
                raise ValueError(f"{FILE}: [review] {key} must be one nonempty line")
            value = value.strip()
        elif key == "name" and cls is Sessions:
            value = session_template(value)
        elif key == "parent" and cls is Sessions:
            if not isinstance(value, str) or "{parent}" not in value:
                raise ValueError(f"{FILE}: [sessions] parent must be a string holding {{parent}}")
            try:
                value.format(parent=1)
            except (ValueError, KeyError, IndexError) as exc:
                raise ValueError(f"{FILE}: [sessions] parent is not a valid template: {exc}") from exc
        elif key == "by" and cls is Merge:
            if value not in MERGE_BY:
                raise ValueError(f"{FILE}: [merge] by must be one of: {', '.join(MERGE_BY)}")
        elif key == "default" and cls is Executor:
            if value not in EXECUTOR_KINDS:
                raise ValueError(f"{FILE}: [executor] default must be one of: {', '.join(EXECUTOR_KINDS)}")
        elif key == "via" and cls is Executor:
            if value not in EXECUTOR_ROUTES:
                raise ValueError(f"{FILE}: [executor] via must be one of: {', '.join(EXECUTOR_ROUTES)}")
        elif key == "agy_fallback" and cls is Executor:
            if value not in AGY_FALLBACKS:
                raise ValueError(f"{FILE}: [executor] agy_fallback must be one of: {', '.join(AGY_FALLBACKS)}")
        elif key in {"agy_model", "agy_project"} and cls is Executor:
            if not isinstance(value, str) or "\n" in value or "\r" in value:
                raise ValueError(f"{FILE}: [executor] {key} must be a single-line string")
            value = value.strip()
        elif key == "scratch_root" and cls is Storage:
            if not isinstance(value, str) or "\n" in value or "\r" in value:
                raise ValueError(f"{FILE}: [storage] scratch_root must be a single-line string")
            value = value.strip()
            if value:
                validate_scratch_root(value)
        elif key == "retention_file" and cls is Storage:
            if not isinstance(value, str) or "\n" in value or "\r" in value:
                raise ValueError(f"{FILE}: [storage] retention_file must be a single-line string")
            value = value.strip()
        elif key == "ignore_dirty" and cls is Storage:
            if (not isinstance(value, list)
                    or not all(isinstance(item, str) and item.strip() and "\n" not in item and "\r" not in item
                               for item in value)):
                raise ValueError(f"{FILE}: [storage] ignore_dirty must be a list of nonempty single-line patterns")
            value = tuple(item.strip() for item in value)
        elif key == "issue":
            if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
                raise ValueError(f"{FILE}: [{name}] issue must be a positive issue number")
        elif not isinstance(value, str) or (not value.strip() and key != "separator"):
            raise ValueError(f"{FILE}: [{name}] {key} must be a nonempty string")
        if cls is Night and ("\n" in value or "\r" in value):
            raise ValueError(f"{FILE}: [night] {key} must be a single line")
        result = replace(result, **{key: value})
    if cls is Review and normalized_line(result.verdict_pass) == normalized_line(result.verdict_changes):
        raise ValueError(f"{FILE}: [review] verdict_pass and verdict_changes must differ")
    if cls is Rule and result.notify_types is not None:
        unknown = [kind for kind in result.notify_types if kind not in result.types]
        if unknown:
            raise ValueError(f"{FILE}: [rule] notify_types {', '.join(unknown)} must be among types: "
                             f"{', '.join(result.types)}")
    return result


def watch_commands(value: object) -> tuple[WatchCommand, ...]:
    """The [watch] commands list, each entry a table of run, every_minutes and optionally for."""
    where = f"{FILE}: [watch] commands"
    if not isinstance(value, list):
        raise ValueError(f"{where} must be a list of tables")
    commands = []
    for entry in value:
        if not isinstance(entry, dict):
            raise ValueError(f"{where} must be a list of tables")
        unknown = sorted(set(entry) - {"run", "every_minutes", "for"})
        if unknown:
            raise ValueError(f"{where}: unknown keys: {', '.join(unknown)}")
        run, every, role = entry.get("run"), entry.get("every_minutes"), entry.get("for")
        try:
            words = shlex.split(run) if isinstance(run, str) and "\n" not in run and "\r" not in run else []
        except ValueError:
            words = []
        if not words:
            raise ValueError(f"{where}: run must be one command line")
        if isinstance(every, bool) or not isinstance(every, (int, float)) or not math.isfinite(every) or every <= 0:
            raise ValueError(f"{where}: every_minutes must be a positive finite number of minutes")
        if role is not None and (not isinstance(role, str) or not role.strip()):
            raise ValueError(f"{where}: for must be a nonempty role name")
        commands.append(WatchCommand(run.strip(), every, role.strip() if role is not None else None))
    return tuple(commands)


def normalized_line(text: str) -> str:
    """A one-line verdict as `ding watch` compares it: width-normalized and stripped."""
    return unicodedata.normalize("NFKC", text).strip()


def repository_root(cwd: Path | None = None) -> Path:
    """The Git work tree holding cwd, or cwd itself outside Git."""
    cwd = cwd or Path.cwd()
    try:
        result = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=cwd, capture_output=True, text=True, timeout=10)
    except FileNotFoundError:
        return cwd
    return Path(result.stdout.strip()) if result.returncode == 0 and result.stdout.strip() else cwd


def load(cwd: Path | None = None, *, root: Path | None = None) -> Config:
    """The kitchen the directory belongs to.

    A code repo registered on this machine (`ding kitchen link`) uses its registered kitchen, so an executor's worktree
    finds the kitchen kept in its own repo. Otherwise the kitchen is the .dkitchen.toml at the checkout's root, if any."""
    root = repository_root(cwd) if root is None else root
    known = kitchens.entries()
    registered = kitchens.lookup(root, known=known)
    if registered is not None:
        code, entry = registered
        if (root / FILE).exists() and root not in BOTH_WARNED:
            BOTH_WARNED.add(root)
            print(f"ding: {root / FILE} is ignored: {code} is linked to the kitchen at {entry.kitchen} "
                  f"({kitchens.registry_path()})", file=sys.stderr)
        if not (entry.kitchen / FILE).exists():
            raise ValueError(f"{kitchens.registry_path()}: {code} is linked to {entry.kitchen}, which has no {FILE}; "
                             "run `ding kitchen link` there again")
        settings = read(entry.kitchen / FILE, entry.kitchen)
        if settings.code_repositories:
            selected = settings.for_code(code)
            if not selected.split or selected.code.lower() != code.lower():
                raise ValueError(f"{entry.kitchen / FILE} no longer declares {code} as a code repository")
            if kitchens.main_checkout(root).resolve() != entry.code.resolve():
                raise ValueError(f"{code} is linked at {entry.code}, not this checkout. Check `ding kitchen link`")
            return with_code_roots(selected, known)
        if settings.code != code:
            raise ValueError(f"{kitchens.registry_path()}: {code} is linked to {entry.kitchen}, whose {FILE} "
                             f"sets code = {settings.code!r}; run `ding kitchen link` there again")
        return replace(settings, code_root=entry.code)
    path = root / FILE
    if not path.exists():
        return Config(root=root)
    settings = read(path, root)
    if settings.code_repositories:
        return with_code_roots(settings, known)
    if settings.split:
        entry = known.get(settings.code)
        if entry is not None and entry.kitchen == root:
            settings = replace(settings, code_root=entry.code)
    return settings


def dispatch_config(where: Path | None) -> Config:
    """Resolve the target before creating any ticket. An unlinked member can look like its own kitchen."""
    target = load(where)
    if where is None or where == Path.cwd().resolve():
        return target
    caller = load()
    if caller.code_repositories and (
            target.repo != caller.repo or target.code_repo() not in caller.code_repositories
            or not kitchens.same_checkout(caller.root, target.root)):
        raise ValueError(f"{where} is not linked to the kitchen at {caller.root}. "
                         "Check code_repositories and run `ding kitchen link` from the kitchen checkout")
    return target


def with_code_roots(settings: Config, known: dict[str, kitchens.Entry]) -> Config:
    """Include only declared checkouts linked to this kitchen, never another kitchen's registry entries."""
    names = {name.lower(): name for name in settings.code_repositories if name != settings.repo}
    roots = {}
    for name, entry in known.items():
        member = names.get(name.lower())
        if (member and kitchens.same_checkout(entry.kitchen, settings.root)
                and (kitchens.origin(entry.code) or "").lower() == member.lower()):
            roots[member] = entry.code
    return replace(settings, code_root=roots.get(settings.code), code_roots=tuple(roots.items()))


def code_repositories(values: object, repo: str | None, code: str | None) -> tuple[str, ...]:
    if not repo or not isinstance(values, list) or not values:
        raise ValueError(f"{FILE}: code_repositories needs repo and a nonempty list of owner/name values")
    primary = code or repo
    names = [primary]
    seen = set()
    for name in values:
        if (not isinstance(name, str) or not kitchens.REPO.fullmatch(name)
                or any(part in (".", "..") for part in name.split("/"))):
            raise ValueError(f"{FILE}: code_repositories entries must look like owner/name")
        if name.lower() in seen:
            raise ValueError(f"{FILE}: duplicate code_repositories entry {name}")
        seen.add(name.lower())
        if name.lower() == primary.lower():
            continue
        if name.lower() == repo.lower():
            raise ValueError(f"{FILE}: omit code to use the kitchen repo itself as a code repository")
        names.append(name)
    return tuple(names) if len(names) > 1 else ()


def read(path: Path, root: Path) -> Config:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"{path}: {exc}") from exc
    sections = {"roles": Roles, "status": Status, "labels": Labels, "log": Log, "sessions": Sessions, "relay": Relay,
                "rule": Rule, "launch": Launch, "executor": Executor, "watch": Watch, "night": Night, "merge": Merge,
                "review": Review, "outbound": Outbound, "storage": Storage}
    if "stations" in data:
        if "roles" in data:
            raise ValueError(f"{FILE}: [stations] and [roles] are the same section; keep only [roles]")
        if path not in RENAME_WARNED:
            RENAME_WARNED.add(path)
            print(f"{FILE}: [stations] is now [roles]; rename the section", file=sys.stderr)
        data["roles"] = data.pop("stations")
    unknown = sorted(set(data) - {"repo", "code", "code_repositories", "shared", "check", "build", *sections})
    if unknown:
        raise ValueError(f"{FILE}: unknown keys: {', '.join(unknown)}")
    repo, code, shared = data.get("repo"), data.get("code"), data.get("shared", False)
    for key, value in (("repo", repo), ("code", code)):
        if value is not None and (not isinstance(value, str) or not kitchens.REPO.fullmatch(value)):
            raise ValueError(f"{FILE}: {key} must look like owner/name")
    if not isinstance(shared, bool):
        raise ValueError(f"{FILE}: shared must be true or false")
    if code is not None and repo is None:
        raise ValueError(f"{FILE}: code needs repo too: repo is the kitchen repo, which holds the tickets")
    if shared and (code is None or code == repo):
        raise ValueError(f"{FILE}: a shared code repo needs a kitchen repo of its own: "
                         "set code to the code repo and repo to a separate kitchen repo")
    if "build" in data and not isinstance(data["build"], dict):
        raise ValueError(f"{FILE}: [build] must be a table")
    check = check_section(data["check"]) if "check" in data else None
    members = code_repositories(data["code_repositories"], repo, code) if "code_repositories" in data else ()
    return Config(root=root, repo=repo, code=code, shared=shared, check=check, code_repositories=members,
                  **{name: section(cls, data[name], name) for name, cls in sections.items() if name in data})
