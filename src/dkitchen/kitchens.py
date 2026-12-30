"""Where each code repo's kitchen lives on this machine.

A kitchen kept in its own kitchen repo is found from the code repo through a registry on each machine,
``$XDG_CONFIG_HOME/dkitchen/kitchens.toml`` (default ``~/.config/dkitchen/kitchens.toml``), keyed by the code repo:

    [kitchens."owner/code"]
    kitchen = "/home/me/kitchens/code"     # the kitchen repo's checkout
    code = "/home/me/projects/code"        # the code repo's main checkout

`ding kitchen link CODE_PATH`, run in the kitchen's checkout, writes the entry. `config.load` reads it when the
working directory belongs to a registered code repo, such as an executor's worktree.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import subprocess
import sys

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

REPO = re.compile(r"[\w.-]+/[\w.-]+")
REMOTE = re.compile(r"[:/]([\w.-]+)/([\w.-]+?)(?:\.git)?/*$")


@dataclass(frozen=True)
class Entry:
    kitchen: Path
    code: Path


def registry_path() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "dkitchen/kitchens.toml"


def repo_of_remote(url: str) -> str | None:
    """owner/name from a GitHub remote URL in any of git's forms, or None."""
    match = REMOTE.search(url.strip())
    return f"{match.group(1)}/{match.group(2)}" if match else None


def origin(root: Path) -> str | None:
    """The owner/name of the checkout's origin remote, read locally, or None."""
    result = subprocess.run(["git", "-C", str(root), "remote", "get-url", "origin"],
                            capture_output=True, text=True, timeout=10, check=False)
    return repo_of_remote(result.stdout) if result.returncode == 0 else None


def main_checkout(path: Path) -> Path:
    """The main checkout of the repository holding path, also when path is inside one of its worktrees."""
    result = subprocess.run(["git", "-C", str(path), "rev-parse", "--path-format=absolute", "--git-common-dir"],
                            capture_output=True, text=True, timeout=10, check=False)
    if result.returncode or not result.stdout.strip():
        raise ValueError(f"{path} is not inside a Git checkout")
    common = Path(result.stdout.strip())
    return common.parent if common.name == ".git" else common


def same_checkout(left: Path, right: Path) -> bool:
    """Compare working copies, including linked worktrees but excluding independent clones."""
    if left.resolve() == right.resolve():
        return True
    try:
        return main_checkout(left).resolve() == main_checkout(right).resolve()
    except ValueError:
        return False


def entries(path: Path | None = None) -> dict[str, Entry]:
    path = path or registry_path()
    if not path.exists():
        return {}
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ValueError(f"{path}: {exc}") from exc
    table = data.get("kitchens", {})
    if set(data) - {"kitchens"} or not isinstance(table, dict):
        raise ValueError(f"{path}: holds only a [kitchens.\"owner/name\"] table per code repo")
    found = {}
    seen = set()
    for repo, values in table.items():
        if (not REPO.fullmatch(repo) or not isinstance(values, dict) or set(values) != {"kitchen", "code"}
                or not all(isinstance(value, str) and os.path.isabs(value) for value in values.values())):
            raise ValueError(f"{path}: [kitchens.\"{repo}\"] must be a code repo owner/name holding absolute "
                             "paths kitchen and code; run `ding kitchen link` again to rewrite it")
        if repo.lower() in seen:
            raise ValueError(f"{path}: multiple kitchen links for {repo}")
        seen.add(repo.lower())
        found[repo] = Entry(kitchen=Path(values["kitchen"]), code=Path(values["code"]))
    return found


def lookup(root: Path, path: Path | None = None, *, known: dict[str, Entry] | None = None) -> tuple[str, Entry] | None:
    """The code repo whose checkout holds root and its registered kitchen, or None.

    Costs nothing on a machine without a registry, so single-repo kitchens run no extra git command."""
    if known is None:
        known = entries(path)
    if not known:
        return None
    repo = origin(root)
    for name, entry in known.items():
        if repo and name.lower() == repo.lower():
            return name, entry
    # A changed origin must not turn a claim from a linked worktree into a ticket on another project.
    checkout = main_checkout(root) if (root / ".git").is_file() else root
    for name, entry in known.items():
        if checkout.resolve() == entry.code.resolve():
            raise ValueError(f"{checkout} was linked as {name} but its origin has changed. "
                             "Check the remote and run `ding kitchen link` again")
    return None


def write(found: dict[str, Entry], path: Path | None = None) -> None:
    path = path or registry_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = []
    for repo in sorted(found):
        entry = found[repo]
        lines += [f"[kitchens.{json.dumps(repo)}]", f"kitchen = {json.dumps(str(entry.kitchen))}",
                  f"code = {json.dumps(str(entry.code))}", ""]
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text("\n".join(lines), encoding="utf-8")
    os.replace(temporary, path)


def show(settings, here: Path) -> int:
    """Print which kitchen this directory belongs to and how it was found."""
    print(f"kitchen: {settings.root}")
    for label, value in (("kitchen repo", settings.kitchen_repo), ("code repo", settings.code_repo)):
        try:
            print(f"{label}: {value()}")
        except ValueError as exc:
            print(f"{label}: unknown ({exc})")
    if settings.split:
        print(f"code checkout: {settings.code_root or 'not linked on this machine; run `ding kitchen link`'}")
    if settings.code_repositories:
        for view in settings.code_configs():
            checkout = view.code_root if view.split else view.root
            print(f"  {view.code_repo()}  {checkout or 'not linked on this machine; run `ding kitchen link`'}")
    print(f"shared: {'yes' if settings.shared else 'no'}")
    print("found: " + ("through " + str(registry_path()) if settings.root != here else "in this checkout"))
    return 0


def link(settings, code_path: str, here: Path) -> int:
    """Register this kitchen checkout for its code repo, whose checkout is at code_path, on this machine."""
    from dkitchen import config, ding

    if settings.root != here or not (here / config.FILE).exists():
        raise ValueError(f"run `ding kitchen link` in the kitchen repo's checkout, beside its {config.FILE}")
    targets = [view.code for view in settings.code_configs() if view.split]
    if not targets:
        raise ValueError(f"{config.FILE} names no separate code repo; set code or code_repositories (and repo) first")
    code = main_checkout(Path(code_path).expanduser().resolve())
    if same_checkout(here, code):
        raise ValueError("The kitchen checkout cannot be linked as a separate code repository")
    found = origin(code)
    target = next((name for name in targets if found and name.lower() == found.lower()), None)
    if target is None:
        raise ValueError(f"{code} is a checkout of {found or 'no GitHub origin'}, not {', '.join(targets)}")
    with ding.writer(registry_path().with_suffix(".lock"), blocking=True):
        known = entries()
        prior = next((name for name in known if name.lower() == target.lower()), None)
        if prior:
            entry = known.pop(prior)
            if (entry.kitchen / config.FILE).exists() and not same_checkout(entry.kitchen, here):
                raise ValueError(f"{target} already has a kitchen at {entry.kitchen}. Check {registry_path()}")
        known[target] = Entry(kitchen=here, code=code)
        write(known)
    print(f"linked {target}: kitchen {here}, code {code} ({registry_path()})")
    return 0


def executor_pointer(settings) -> str:
    """What an executor working in a code repo worktree must know about its kitchen, given at dispatch.

    Codex receives it as the thread's developer instructions, which stay through compaction; a Claude Code executor
    gets it at the top of its first message."""
    root = settings.root
    return (f"This session works for a dkitchen kitchen kept apart from this repository. Its house rules are in "
            f"{root}: read {root / 'AGENTS.md'} before anything else and follow it, reading its docs/agents/ links "
            f"under {root}. Tickets are issues in {settings.kitchen_repo()}, and '#N' means a ticket there. This "
            f"repository, {settings.code_repo()}, receives only PRs and code issues: open them with `ding pr` and "
            f"`ding code-issue`, written as {root / 'docs/agents/contributing.md'} says. `ding` run anywhere in "
            "this repository finds the kitchen by itself.")


def code_checkout(settings, where: Path | None = None) -> Path:
    """The code repo checkout holding `where` (default: the working directory): the kitchen's own checkout in a
    single-repo kitchen, refused when a split kitchen's code repo is not checked out there."""
    from dkitchen import config

    if not settings.split:
        return settings.root
    root = config.repository_root(where)
    if (origin(root) or "").lower() != settings.code.lower():
        raise ValueError(f"{root} is not a checkout of the code repo {settings.code}; run this in one of its worktrees")
    return root
