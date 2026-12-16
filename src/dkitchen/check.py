"""Repo checks: layout rules on what a change adds, then whole-tree tools and the repo's own checks.

- check: compare --base with the working tree (tracked files, plus untracked ones Git does not ignore). Layout rules
  apply to added files only; Ruff, the import contracts, and the repo's own commands look at the whole tree; a change
  to a check needs a Guard-change trailer, and one that adds a check needs its `exit:` clause; the kitchen's rule files
  are held to the byte caps in [check]. Exits 1 on any problem, 2 when the check cannot run.
- map: each Python module under an area, with the first line of its docstring.
The areas and switches come from [tool.dkitchen.check] in the code repo's pyproject.toml when it has one, else from
the [check] table of .dkitchen.toml.
"""
from __future__ import annotations

import ast
from concurrent.futures import ThreadPoolExecutor
from fnmatch import fnmatch
import inspect
import io
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tokenize

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

from dkitchen import kitchens
from dkitchen.config import FILE, Check, Config, check_section

ROOT_FILES = ("README*", "LICENSE*", "COPYING*", "NOTICE*", "CHANGELOG*", "CONTRIBUTING*", "CODE_OF_CONDUCT*",
              "SECURITY*", "CITATION*", "AGENTS.md", "CLAUDE.md", "GEMINI.md", "GLOSSARY.md", "GLOSSARY-MAP.md",
              "pyproject.toml", "setup.py", "setup.cfg", "MANIFEST.in", "requirements*.txt", "*.lock", "Makefile",
              "Dockerfile", "environment.yml", "tox.ini", "noxfile.py", "conftest.py")
CODE = {".py", ".pyi", ".ipynb", ".sh", ".bash", ".zsh", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".c", ".cc",
        ".cpp", ".h", ".hpp", ".rs", ".go", ".java", ".r", ".jl", ".lua", ".pl", ".rb"}
TICKET = re.compile(r"(?i)(?:^|[^a-z])(?:issue|ticket)[-_]?\d+")
VERSION = re.compile(r"(?i)(?:^|[_-])v\d+(?=$|[_.-])")
SNAKE = re.compile(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*")
TRAILER = re.compile(r"#?\d+\s+\S")
EXIT = re.compile(r"(?i)(?<![\w-])exit:\s*\S")
RULE_FILES = ("AGENTS.md", "CLAUDE.md", "GEMINI.md", ".claude/CLAUDE.md", "docs/agents/**/*.md",
              ".agents/skills/**/SKILL.md", ".claude/skills/**/SKILL.md")
RULE_HISTORY = "docs/agents/improve-kitchen-history.md"
STANDARD = "docs/agents/code.md"
PYPROJECT_TABLE = "[tool.dkitchen.check]"
NO_TABLE = f"{FILE} has no [check] table and pyproject.toml has no [tool.dkitchen.check] table"
IGNORED_WARNED: set[Path] = set()  # code checkouts already told that the kitchen's [check] is ignored


class CheckError(RuntimeError):
    """The check could not run."""


def git(root: Path, *args: str) -> str:
    result = subprocess.run(["git", "-c", "core.quotePath=false", *args], cwd=root, capture_output=True, text=True)
    if result.returncode:
        raise CheckError(f"git {' '.join(args)}: {result.stderr.strip()}")
    return result.stdout


def paths(output: str) -> list[str]:
    return sorted(filter(None, output.split("\0")))


def untracked(root: Path) -> list[str]:
    return paths(git(root, "ls-files", "--others", "--exclude-standard", "-z"))


def diff_files(root: Path, base: str) -> tuple[set[str], set[str]]:
    """Tracked files changed and added against `base`, in one Git call."""
    tokens = [item for item in git(root, "diff", "--name-status", "-z", "--no-renames", base, "--").split("\0") if item]
    changed, added = set(), set()
    for index in range(0, len(tokens) - 1, 2):
        status, path = tokens[index], tokens[index + 1]
        changed.add(path)
        if status == "A":
            added.add(path)
    return changed, added


def finding(path: str, rule: str, message: str, line: int | None = None) -> dict:
    return {"file": path, "line": line, "rule": rule, "message": message}


def area_of(path: str, areas: dict[str, str]) -> str | None:
    """The longest area path that holds `path`."""
    holding = [area for area in areas if path == area or path.startswith(area + "/")]
    return max(holding, key=len) if holding else None


def is_test(name: str) -> bool:
    return name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py"))


def _docstring_line_ast(source: str) -> str | None:
    try:
        docstring = ast.get_docstring(ast.parse(source))
    except SyntaxError:
        return None
    return docstring.strip().splitlines()[0].strip() if docstring and docstring.strip() else None


def docstring_line(source: str) -> str | None:
    """The first line of a module's docstring; None when it has none or does not parse."""
    try:
        tokens = tokenize.generate_tokens(io.StringIO(source).readline)
        first = None
        for token in tokens:
            if token.type in {tokenize.ENCODING, tokenize.NL, tokenize.NEWLINE, tokenize.COMMENT}:
                continue
            first = token
            break
        if first is None:
            return None
        if first.type == tokenize.OP and first.string == "(":
            return _docstring_line_ast(source)
        if first.type != tokenize.STRING:
            return None
        nxt = None
        for token in tokens:
            if token.type in {tokenize.COMMENT, tokenize.NL}:
                continue
            nxt = token
            break
        if nxt is not None and not (
            nxt.type in {tokenize.NEWLINE, tokenize.ENDMARKER}
            or (nxt.type == tokenize.OP and nxt.string == ";")
        ):
            return _docstring_line_ast(source)
        value = ast.literal_eval(first.string)
    except (SyntaxError, ValueError, tokenize.TokenError, IndentationError):
        return None
    if not isinstance(value, str):
        return None
    docstring = inspect.cleandoc(value)
    return docstring.strip().splitlines()[0].strip() if docstring.strip() else None


def layout(root: Path, base: str, check: Check, table: str = "[check]", *,
           untracked_files: list[str] | None = None, added_files: set[str] | None = None,
           tracked_files: list[str] | None = None) -> list[dict]:
    """Layout rules on every file the working tree adds against `base`."""
    untracked_set = set(untracked(root) if untracked_files is None else untracked_files)
    added = sorted((diff_files(root, base)[1] if added_files is None else added_files) | untracked_set)
    areas = check.areas()
    tops = {area.split("/")[0] for area in areas}
    allowed = ROOT_FILES + check.root_files
    base_dirs: set[str] | None = None
    tree: set[str] | None = None
    findings, studies = [], set()
    for path in added:
        parts = PurePosixPath(path).parts
        name = parts[-1]
        if parts[0].startswith("."):
            continue
        if len(parts) == 1:
            if not any(fnmatch(name, pattern) for pattern in allowed):
                findings.append(finding(path, "root-file", "a new top-level file; put it in an area, or list it in "
                                        f"{table} root_files"))
            continue
        area = area_of(path, areas)
        if area is None:
            if parts[0] not in tops:
                findings.append(finding(path, "top-level-dir", f"{parts[0]}/ is in no area; use an existing area, or "
                                        f"add the folder to one in {table}"))
            else:
                findings.append(finding(path, "no-area", "in no area; move it into one, or add its folder to an area "
                                        f"in {table}"))
            continue
        kind = areas[area]
        relative = PurePosixPath(path).relative_to(area).parts
        suffix = PurePosixPath(name).suffix.lower()
        if kind == "vendor":
            continue
        if kind == "outputs":
            findings.append(finding(path, "output-tracked", "outputs stay out of Git; add the folder to .gitignore"))
            continue
        if TICKET.search(path):
            findings.append(finding(path, "ticket-in-path", "name it for what it is; the ticket number goes in the "
                                    "commit message or metadata"))
        if kind in {"library", "tools"} and VERSION.search(PurePosixPath(name).stem):
            findings.append(finding(path, "version-copy", "change the existing module instead of adding a version "
                                    "copy"))
        if kind in {"docs", "assets"} and suffix in CODE:
            findings.append(finding(path, "code-in-docs", f"{kind} holds no code; move it into the library, tools, "
                                    "or experiments area"))
        if is_test(name) and (kind != "tests" or len(relative) < 2 or not re.fullmatch(r"test_\w+\.py", name)):
            tests = check.tests[0] if check.tests else "tests"
            findings.append(finding(path, "test-placement", f"tests go in {tests}/<package>/test_<behaviour>.py, "
                                    "mirroring the code they test"))
        if kind == "experiments" and len(relative) >= 2 and relative[0] not in studies:
            study = relative[0]
            studies.add(study)
            if base_dirs is None:
                base_dirs = set(git(root, "ls-tree", "-r", "-d", "--name-only", base).splitlines())
                tree = set(paths(git(root, "ls-files", "-z")) if tracked_files is None else tracked_files) | untracked_set
            if f"{area}/{study}" not in base_dirs and (
                    not SNAKE.fullmatch(study) or f"{area}/{study}/__init__.py" not in tree):
                findings.append(finding(f"{area}/{study}", "study-layout", "a new study folder is snake_case and "
                                        "holds an __init__.py"))
        if kind == "library" and suffix == ".py":
            source = (root / path).read_text(encoding="utf-8", errors="replace")
            if source.strip() and _docstring_line_ast(source) is None:
                findings.append(finding(path, "module-docstring", "start the module with a docstring whose first "
                                        "line says what it is for", 1))
    return findings


def toml_at(root: Path, revision: str | None, name: str) -> dict:
    """A TOML file at a revision, or in the working tree when revision is None; empty when it is missing."""
    if revision is None:
        path = root / name
        text = path.read_text(encoding="utf-8") if path.is_file() else ""
    else:
        result = subprocess.run(["git", "show", f"{revision}:{name}"], cwd=root, capture_output=True, text=True)
        text = result.stdout if result.returncode == 0 else ""
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise CheckError(f"{name} at {revision or 'the working tree'}: {exc}") from exc


def settings(config: Config, root: Path) -> tuple[Check | None, bool]:
    """The check settings in force and whether they came from the code repo's pyproject.toml.

    A [tool.dkitchen.check] table in `root`'s pyproject.toml wins over the kitchen's [check], so a repo can run the
    same checks without the kitchen. Raises ValueError when that table is malformed."""
    path = root / "pyproject.toml"
    if path.is_file():
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except tomllib.TOMLDecodeError as exc:
            raise ValueError(f"{path}: {exc}") from exc
        table = pyproject_check(data)
        if table is not None:
            if config.check is not None and root not in IGNORED_WARNED:
                IGNORED_WARNED.add(root)
                print(f"ding: {config.root / FILE} [check] is ignored: {path} has [tool.dkitchen.check]",
                      file=sys.stderr)
            return check_section(table, "pyproject.toml", PYPROJECT_TABLE), True
    return config.check, False


def pyproject_check(data: dict) -> object:
    table = data.get("tool", {})
    table = table.get("dkitchen", {}) if isinstance(table, dict) else {}
    return table.get("check") if isinstance(table, dict) else None


def check_table(pyproject: dict, kitchen: dict) -> dict:
    """The check settings as written: the pyproject table when there is one, else the kitchen's."""
    table = pyproject_check(pyproject)
    table = kitchen.get("check") if table is None else table
    return table if isinstance(table, dict) else {}


def guard_changes(root: Path, base: str, check: Check, *, own_config: bool = True, from_pyproject: bool = False,
                  kitchen_check: bool = False, untracked_files: list[str] | None = None,
                  changed_files: set[str] | None = None, added_files: set[str] | None = None) -> tuple[list[str], list[str]]:
    """What this change does to the checks, and which of that adds a mechanism.

    The changes are the checks' settings, CI, and the repo's own check scripts. The additions are a new `commands`
    entry, a switch turned on, and a new check script or workflow file.

    `own_config` is false when the checks' settings live in a kitchen repo apart from the code repo; changes to
    them are that repo's business, and the code repo's tools and CI are still guarded. `from_pyproject` is true when the
    settings in use are the code repo's own [tool.dkitchen.check]; the kitchen's [check] is then not a check.
    `kitchen_check` says a kitchen apart from the code repo has a [check], so checks were already in force at `base`."""
    changes, added = [], []
    old, new = toml_at(root, base, "pyproject.toml"), toml_at(root, None, "pyproject.toml")
    before, after = (toml_at(root, base, FILE), toml_at(root, None, FILE)) if own_config else ({}, {})
    if pyproject_check(old) is None and "check" not in before and not (kitchen_check and not own_config):
        return [], []  # no checks were in force at base: they are being installed
    if own_config:
        names = ("merge",) if from_pyproject else ("check", "merge")
        changes = [f"{FILE} [{name}]" for name in names if before.get(name) != after.get(name)]
    if pyproject_check(old) != pyproject_check(new):
        changes.append(f"pyproject.toml {PYPROJECT_TABLE}")
    changes += [f"pyproject.toml [tool.{name}]" for name in ("ruff", "importlinter")
                if old.get("tool", {}).get(name) != new.get("tool", {}).get(name)]
    if own_config or pyproject_check(old) is not None:
        was, now = check_table(old, before), check_table(new, after)
        added += [f"command `{' '.join(argv)}`" for argv in now.get("commands", [])
                  if argv not in was.get("commands", [])]
        added += [f"{name} switched on" for name in ("ruff", "imports")
                  if now.get(name, True) and not was.get(name, True)]
    if changed_files is None or added_files is None:
        diff_changed, diff_added = diff_files(root, base)
        changed_files = diff_changed if changed_files is None else changed_files
        added_files = diff_added if added_files is None else added_files
    untracked_set = set(untracked(root) if untracked_files is None else untracked_files)
    changed = changed_files | untracked_set
    created = added_files | untracked_set
    scripts = {item for argv in check.commands for item in argv if (root / item).is_file()}
    guards = {path for path in changed if path.startswith(".github/workflows/") or path in scripts}
    changes += sorted(guards)
    added += [f"new file {path}" for path in sorted(guards & created)]
    return changes, added


def guard_trailers(root: Path, base: str) -> list[str]:
    """The valid Guard-change trailers on the commits after `base`."""
    log = git(root, "log", "--format=%(trailers:key=Guard-change,valueonly,separator=%x00)%x00", f"{base}..HEAD", "--")
    return [value.strip() for value in log.split("\0") if TRAILER.match(value.strip())]


def rule_sizes(root: Path) -> dict[str, int]:
    """The bytes of each agent-readable rule file under `root`, but for the improve-kitchen history."""
    files = {path for pattern in RULE_FILES for path in root.glob(pattern) if path.is_file()}
    sizes = {path.relative_to(root).as_posix(): path.stat().st_size for path in sorted(files)}
    sizes.pop(RULE_HISTORY, None)
    return sizes


def rule_size_findings(sizes: dict[str, int], check: Check, table: str) -> list[dict]:
    retire = "a rule added must retire text of equal size"
    findings = [finding(path, "rule-size", f"{size} bytes, over the {check.rule_bytes_file}-byte cap per file "
                        f"({table} rule_bytes_file); {retire}")
                for path, size in sizes.items() if check.rule_bytes_file and size > check.rule_bytes_file]
    total = sum(sizes.values())
    if check.rule_bytes_total and total > check.rule_bytes_total:
        findings.append(finding(".", "rule-size", f"the rule files total {total} bytes, over the "
                                f"{check.rule_bytes_total}-byte cap ({table} rule_bytes_total); {retire}"))
    return findings


def run_tool(root: Path, rule: str, argv: list[str], table: str = "[check]") -> dict | None:
    if shutil.which(argv[0]) is None:
        return finding(".", rule, f"{argv[0]} is not installed; install it, or turn {rule} off in {table}")
    result = subprocess.run(argv, cwd=root, capture_output=True, text=True)
    if result.returncode:
        output = (result.stdout + result.stderr).strip()
        return finding(".", rule, f"`{' '.join(argv)}` failed:\n{output}")
    return None


def check(args, config: Config) -> int:
    try:
        root = kitchens.code_checkout(config)
        found, from_pyproject = settings(config, root)
    except (OSError, ValueError) as error:
        print(f"ding check: {error}", file=sys.stderr)
        return 2
    if found is None:
        print(f"ding check: {NO_TABLE}; the build-repo skill sets it up", file=sys.stderr)
        return 2
    standard = found.rules or (STANDARD if not config.split else str(config.root / STANDARD))
    try:
        base = git(root, "rev-parse", "--verify", "--end-of-options", f"{args.base}^{{commit}}").strip()
        table = PYPROJECT_TABLE if from_pyproject else "[check]"
        untracked_files = untracked(root)
        changed_files, added_files = diff_files(root, base)
        findings = layout(root, base, found, table, untracked_files=untracked_files, added_files=added_files)
        excluded = ",".join(found.vendor + found.outputs)
        exclude = ["--extend-exclude", excluded] if excluded else []
        tools = []
        if found.ruff:
            tools += [("ruff", ["ruff", "check", "--quiet", *exclude, "."]),
                      ("format", ["ruff", "format", "--check", "--quiet", *exclude, "."])]
        if found.imports:
            tools.append(("imports", ["lint-imports"]))
        tools += [("command", [*argv, "--base", base]) for argv in found.commands]
        if len(tools) > 1:
            with ThreadPoolExecutor(max_workers=min(4, len(tools))) as pool:
                tool_results = list(pool.map(lambda entry: run_tool(root, entry[0], entry[1], table), tools))
        else:
            tool_results = [run_tool(root, rule, argv, table) for rule, argv in tools]
        findings += [item for item in tool_results if item]
        changes, added = guard_changes(root, base, found, own_config=not config.split, from_pyproject=from_pyproject,
                                       kitchen_check=config.check is not None, untracked_files=untracked_files,
                                       changed_files=changed_files, added_files=added_files)
        trailers = guard_trailers(root, base)
        if changes and not trailers:
            findings.append(finding(".", "guard-change", "this change touches the checks (" + ", ".join(changes) +
                                    "); add a commit trailer `Guard-change: #<ticket> <reason>`"))
        if added and not any(EXIT.search(trailer) for trailer in trailers):
            findings.append(finding(".", "guard-exit", "this change adds a check (" + ", ".join(added) + "); a "
                                    "Guard-change trailer must say when it can go: `Guard-change: #<ticket> <what it "
                                    "protects>; exit: <condition>`"))
        sizes = rule_sizes(config.root)
        findings += rule_size_findings(sizes, found, table)
    except (CheckError, OSError) as error:
        print(f"ding check: {error}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps({"base": base, "findings": findings, "guard_changes": changes, "added_guards": added,
                          "trailers": trailers, "rule_bytes": {"files": sizes, "total": sum(sizes.values())}},
                         ensure_ascii=False, indent=2))
    else:
        for item in findings:
            location = item["file"] + (f":{item['line']}" if item["line"] else "")
            print(f"{location}: {item['rule']}: {item['message']}")
        for trailer in trailers:
            print(f"Guard-change: {trailer}")
        print(f"ding check: {len(findings)} problem(s); rules in {standard}" if findings else "ding check: passed")
    return int(bool(findings))


def module_map(args, config: Config) -> int:
    try:
        root = kitchens.code_checkout(config)
        found = settings(config, root)[0]
        if found is None and not args.paths:
            print(f"ding map: {NO_TABLE}; name the folders to map", file=sys.stderr)
            return 2
        folders = [path.strip("/") for path in args.paths] or list(found.library)
        files = set(paths(git(root, "ls-files", "-z", "--", *folders))) | {
            path for path in untracked(root) if area_of(path, dict.fromkeys(folders, "")) is not None}
    except (CheckError, OSError, ValueError) as error:
        print(f"ding map: {error}", file=sys.stderr)
        return 2
    for path in sorted(path for path in files if path.endswith(".py")):
        source = (root / path).read_text(encoding="utf-8", errors="replace")
        print(f"{path}: {docstring_line(source) or '(no docstring)'}")
    return 0
