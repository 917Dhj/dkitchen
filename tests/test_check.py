"""`ding check` and `ding map` on a small Git repo laid out the way build-repo sets one up."""
import json
from pathlib import Path
import shutil
import subprocess
from dataclasses import replace
from types import SimpleNamespace

import pytest

from dkitchen import check, config

KITCHEN = """\
[check]
library = ["pkg"]
tools = ["scripts"]
experiments = ["experiments"]
tests = ["tests"]
docs = ["docs"]
outputs = ["outputs"]
assets = ["configs"]
vendor = ["third_party"]
"""

PYPROJECT = """\
[tool.ruff]
line-length = 120

[tool.ruff.lint]
select = ["F", "E9", "B006", "B008", "B011", "B012", "B018", "B023", "PGH004"]

[tool.importlinter]
root_packages = ["pkg", "experiments"]

[[tool.importlinter.contracts]]
name = "The library does not import experiments"
type = "forbidden"
source_modules = ["pkg"]
forbidden_modules = ["experiments"]
"""

FILES = {
    ".dkitchen.toml": KITCHEN,
    "pyproject.toml": PYPROJECT,
    "README.md": "# Demo\n",
    ".gitignore": "outputs/\n",
    ".github/workflows/dkitchen.yml": "name: dkitchen\n",
    "pkg/__init__.py": '"""The demo library."""\n',
    "pkg/core.py": '"""Core arithmetic."""\n\n\ndef add(a, b):\n    return a + b\n',
    "pkg/old_v1.py": '"""An old version copy that predates the checks."""\n',
    "scripts/tool.py": '"""A workflow tool."""\n',
    "experiments/__init__.py": "",
    "experiments/study/__init__.py": "",
    "experiments/study/run.py": "from pkg.core import add\n\nprint(add(1, 2))\n",
    "tests/pkg/test_core.py": "from pkg.core import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n",
    "docs/guide.md": "Prose only.\n",
    "configs/run.yaml": "seed: 1\n",
    "third_party/lib/thing_v2.py": "import os\n",
}


def git(root, *args):
    return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True).stdout.strip()


def write(root, files):
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


@pytest.fixture
def repo(tmp_path):
    if not (shutil.which("ruff") and shutil.which("lint-imports")):
        pytest.skip("needs ruff and import-linter (pip install -e '.[dev]')")
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.email", "test@example.com")
    git(root, "config", "user.name", "Test")
    write(root, FILES)
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "Set up the repo")
    return SimpleNamespace(root=root, base=git(root, "rev-parse", "HEAD"))


def change(repo, files, message="Change", remove=()):
    write(repo.root, files)
    for name in remove:
        (repo.root / name).unlink()
    git(repo.root, "add", "-A")
    git(repo.root, "commit", "-q", "-m", message)


def run(repo, capsys):
    code = check.check(SimpleNamespace(base=repo.base, json=True), config.load(repo.root))
    out = capsys.readouterr().out
    return code, (json.loads(out) if out.strip() else None)


def rules(result):
    return sorted({item["rule"] for item in result["findings"]})


def test_a_compliant_change_passes(repo, capsys):
    change(repo, {"pkg/stats.py": '"""Summary statistics."""\n\n\ndef mean(xs):\n    return sum(xs) / len(xs)\n',
                  "tests/pkg/test_stats.py": "from pkg.stats import mean\n\n\ndef test_mean():\n    assert mean([1, 3]) == 2\n",
                  "experiments/ablation/__init__.py": "", "experiments/ablation/run.py": "print(1)\n",
                  "docs/notes.md": "More prose.\n", "GEMINI.md": "Standing role pointers.\n", "notes.md": "x"})
    code, result = run(repo, capsys)
    assert rules(result) == ["root-file"]  # notes.md at the top level is the one slip
    change(repo, {}, "Drop the top-level note", remove=["notes.md"])
    code, result = run(repo, capsys)
    assert (code, result["findings"]) == (0, [])


# The seven changes from the build-repo plan that must turn CI red. A broken existing test is the CI tests job's
# to catch, not ding check's; the other six are below.
@pytest.mark.parametrize("files, rule", [
    ({"pkg/core_v2.py": '"""Core arithmetic, again."""\n'}, "version-copy"),
    ({"pkg/issue12_fix.py": '"""A fix named for its ticket."""\n'}, "ticket-in-path"),
    ({"newdir/thing.py": '"""Somewhere new."""\n'}, "top-level-dir"),
    ({"pkg/leak.py": '"""Reaches into a study."""\n\nimport experiments.study  # noqa: F401\n'}, "imports"),
    ({"pkg/bare.py": "def f():\n    return 1\n"}, "module-docstring"),
])
def test_each_violation_turns_the_check_red(repo, capsys, files, rule):
    change(repo, files)
    code, result = run(repo, capsys)
    assert code == 1
    assert rule in rules(result)


def test_changing_the_checks_needs_a_guard_change_trailer(repo, capsys):
    change(repo, {".dkitchen.toml": KITCHEN.replace('vendor = ["third_party"]', 'vendor = ["third_party", "pkg/gen"]')})
    code, result = run(repo, capsys)
    assert (code, rules(result)) == (1, ["guard-change"])
    assert result["guard_changes"] == [".dkitchen.toml [check]"]
    git(repo.root, "commit", "-q", "--allow-empty", "-m", "Explain the change\n\nGuard-change: #12 generated code is vendored")
    code, result = run(repo, capsys)
    assert code == 0 and result["trailers"] == ["#12 generated code is vendored"]


@pytest.mark.parametrize("files", [
    {"pyproject.toml": PYPROJECT.replace("line-length = 120", "line-length = 100")},
    {".github/workflows/dkitchen.yml": "name: dkitchen\non: push\n"},
])
def test_ruff_imports_and_ci_changes_are_guard_changes(repo, capsys, files):
    change(repo, files)
    assert rules(run(repo, capsys)[1]) == ["guard-change"]


def test_a_trailer_without_ticket_and_reason_does_not_count(repo, capsys):
    change(repo, {".github/workflows/dkitchen.yml": "name: changed\n"}, "CI\n\nGuard-change: because")
    assert rules(run(repo, capsys)[1]) == ["guard-change"]


def test_installing_the_checks_is_not_a_guard_change(repo, capsys):
    git(repo.root, "rm", "-q", ".dkitchen.toml")
    git(repo.root, "commit", "-q", "-m", "No checks yet")
    repo.base = git(repo.root, "rev-parse", "HEAD")
    change(repo, {".dkitchen.toml": KITCHEN})
    assert run(repo, capsys)[0] == 0


@pytest.mark.parametrize("files, rule", [
    ({"results.pkl": "x"}, "root-file"),
    ({"pkg/sub/deep_v3.py": '"""Deep copy."""\n'}, "version-copy"),
    ({"scripts/run_v2.py": '"""A tool copy."""\n'}, "version-copy"),
    ({"docs/plot.py": "print(1)\n"}, "code-in-docs"),
    ({"configs/hook.sh": "echo\n"}, "code-in-docs"),
    ({"tests/test_flat.py": "def test_x():\n    pass\n"}, "test-placement"),
    ({"pkg/test_inline.py": '"""Tests in the library."""\n'}, "test-placement"),
    ({"experiments/NewStudy/run.py": "print(1)\n"}, "study-layout"),
    ({"experiments/missing_init/run.py": "print(1)\n"}, "study-layout"),
    ({"pkg/unused.py": '"""Unused import."""\n\nimport os\n'}, "ruff"),
    ({"pkg/ugly.py": '"""Badly formatted."""\nx=1\n'}, "format"),
])
def test_other_layout_and_tool_rules(repo, capsys, files, rule):
    change(repo, files)
    code, result = run(repo, capsys)
    assert code == 1 and rule in rules(result), result


def test_an_output_forced_into_git_is_reported(repo, capsys):
    write(repo.root, {"outputs/run/summary.json": "{}"})
    git(repo.root, "add", "-f", "outputs/run/summary.json")
    git(repo.root, "commit", "-q", "-m", "Commit an output")
    assert "output-tracked" in rules(run(repo, capsys)[1])


def test_files_already_on_base_and_vendor_code_are_left_alone(repo, capsys):
    change(repo, {"pkg/old_v1.py": '"""An old version copy, edited."""\n',
                  "third_party/lib/other_v9.py": "import sys\n"})
    assert run(repo, capsys)[0] == 0


def test_untracked_files_count_as_added(repo, capsys):
    write(repo.root, {"pkg/draft_v2.py": '"""Not yet committed."""\n'})
    assert "version-copy" in rules(run(repo, capsys)[1])


def test_switches_turn_tools_off(repo, capsys):
    change(repo, {".dkitchen.toml": KITCHEN + "ruff = false\nimports = false\n",
                  "pkg/unused.py": '"""Unused import."""\n\nimport os\n'},
           "Turn tools off\n\nGuard-change: #3 cleanup ticket first")
    assert run(repo, capsys)[0] == 0


def test_repo_commands_get_the_base_and_fail_the_check(repo, capsys):
    script = 'import sys\n\nprint("base", sys.argv[-1])\nsys.exit(1 if "bad" in open("pkg/core.py").read() else 0)\n'
    command = '\ncommands = [["python", "scripts/check_bad.py"]]\n'
    change(repo, {"scripts/check_bad.py": '"""Fails on the word bad."""\n\n' + script, ".dkitchen.toml": KITCHEN + command},
           "Add a repo check\n\nGuard-change: #4 a lesson; exit: when the lesson is a lint rule")
    code, result = run(repo, capsys)
    assert (code, result["findings"]) == (0, [])
    change(repo, {"pkg/core.py": '"""Core arithmetic, now bad."""\n'})
    code, result = run(repo, capsys)
    assert code == 1 and rules(result) == ["command"]
    assert f"base {repo.base}" in result["findings"][0]["message"]


def test_check_cannot_run_without_config_or_base(repo, capsys):
    (repo.root / ".dkitchen.toml").unlink()
    assert check.check(SimpleNamespace(base=repo.base, json=False), config.load(repo.root)) == 2
    write(repo.root, {".dkitchen.toml": KITCHEN})
    assert check.check(SimpleNamespace(base="nope", json=False), config.load(repo.root)) == 2
    assert "ding check:" in capsys.readouterr().err


def test_text_output_names_file_rule_and_where_the_rules_live(repo, capsys):
    change(repo, {"pkg/core_v2.py": '"""Copy."""\n'})
    assert check.check(SimpleNamespace(base=repo.base, json=False), config.load(repo.root)) == 1
    out = capsys.readouterr().out
    assert "pkg/core_v2.py: version-copy:" in out and "docs/agents/code.md" in out


def test_map_lists_modules_with_their_docstring(repo, capsys):
    write(repo.root, {"pkg/bare.py": "x = 1\n"})
    assert check.module_map(SimpleNamespace(paths=[]), config.load(repo.root)) == 0
    out = capsys.readouterr().out.splitlines()
    assert "pkg/core.py: Core arithmetic." in out and "pkg/bare.py: (no docstring)" in out
    assert not any(line.startswith("scripts/") for line in out)
    assert check.module_map(SimpleNamespace(paths=["scripts"]), config.load(repo.root)) == 0
    assert capsys.readouterr().out == "scripts/tool.py: A workflow tool.\n"


@pytest.mark.parametrize("text, error", [
    ('[check]\nlibrary = ["pkg"]\nlibary = ["x"]', "unknown keys in \\[check\\]: libary"),
    ('[check]\nlibrary = ["pkg"]\ntools = ["pkg"]', "'pkg' is in both library and tools"),
    ('[check]\nlibrary = ["../pkg"]', "relative path inside the repo"),
    ('[check]\nlibrary = [".hidden"]', "relative path inside the repo"),
    ('[check]\nroot_files = ["a/b"]\nlibrary = ["pkg"]', "top-level file name"),
    ('[check]\nruff = "yes"\nlibrary = ["pkg"]', "ruff must be true or false"),
    ('[check]\ncommands = [[]]\nlibrary = ["pkg"]', "commands must be a list of nonempty argv lists"),
    ('[check]\nrule_bytes_total = -1\nlibrary = ["pkg"]', "rule_bytes_total must be a non-negative whole number"),
    ('[check]\nrule_bytes_file = "10k"\nlibrary = ["pkg"]', "rule_bytes_file must be a non-negative whole number"),
    ('[check]\nrule_bytes_file = true\nlibrary = ["pkg"]', "rule_bytes_file must be a non-negative whole number"),
    ("[check]\nruff = true", "names no area"),
    ("build = 1", "\\[build\\] must be a table"),
])
def test_bad_check_config_is_refused(tmp_path, text, error):
    (tmp_path / config.FILE).write_text(text)
    with pytest.raises(ValueError, match=error):
        config.load(tmp_path)


def test_build_notes_are_skipped(tmp_path):
    (tmp_path / config.FILE).write_text('[build.infra]\nrunner = "anything"\n[build.repo]\nnote = 1\n')
    assert config.load(tmp_path).check is None


TABLE = KITCHEN.replace("[check]", "[tool.dkitchen.check]")


def adopt(repo, table=TABLE, drop_kitchen=True):
    """Move the settings into the repo's own pyproject.toml, as a committed change."""
    if drop_kitchen:
        git(repo.root, "rm", "-q", ".dkitchen.toml")
    change(repo, {"pyproject.toml": PYPROJECT + "\n" + table}, "Adopt")
    repo.base = git(repo.root, "rev-parse", "HEAD")


def test_pyproject_table_alone_drives_check_and_map(repo, capsys):
    adopt(repo)
    assert not (repo.root / ".dkitchen.toml").exists()
    change(repo, {"pkg/core_v2.py": '"""Copy."""\n'})
    code, result = run(repo, capsys)
    assert (code, rules(result)) == (1, ["version-copy"])
    write(repo.root, {"pkg/bare.py": "x = 1\n"})
    assert check.module_map(SimpleNamespace(paths=[]), config.load(repo.root)) == 0
    assert "pkg/bare.py: (no docstring)" in capsys.readouterr().out


def test_pyproject_table_wins_over_the_kitchen_and_says_so_once(repo, capsys, monkeypatch):
    monkeypatch.setattr(check, "IGNORED_WARNED", set())
    adopt(repo, TABLE.replace('"pkg"', '"lib"'),
          drop_kitchen=False)
    change(repo, {"pkg/core_v2.py": '"""Copy."""\n'})
    args = SimpleNamespace(base=repo.base, json=True)
    assert check.check(args, config.load(repo.root)) == 1
    check.check(args, config.load(repo.root))
    captured = capsys.readouterr()
    err = captured.err
    assert json.loads(captured.out.split("\n}\n")[0] + "\n}")["findings"][0]["rule"] == "top-level-dir"
    assert err.count(f"ding: {repo.root / '.dkitchen.toml'} [check] is ignored: {repo.root / 'pyproject.toml'} "
                     "has [tool.dkitchen.check]") == 1


def test_rules_key_sets_the_printed_pointer(repo, capsys):
    adopt(repo, TABLE + 'rules = "https://example.com/rules"\n')
    change(repo, {"pkg/core_v2.py": '"""Copy."""\n'})
    assert check.check(SimpleNamespace(base=repo.base, json=False), config.load(repo.root)) == 1
    assert "rules in https://example.com/rules" in capsys.readouterr().out


@pytest.mark.parametrize("text, error", [
    ('[tool.dkitchen.check]\nlibrary = ["pkg"]\nlibary = ["x"]', "pyproject.toml: unknown keys in "
     "\\[tool.dkitchen.check\\]: libary"),
    ('[tool.dkitchen.check]\nlibrary = ["pkg"]\nruff = "yes"', "pyproject.toml: \\[tool.dkitchen.check\\] ruff must be"),
    ('[tool.dkitchen.check]\nlibrary = ["pkg"]\nrules = 3', "pyproject.toml: \\[tool.dkitchen.check\\] rules must be a string"),
    ("[tool.dkitchen.check]\nruff = true", "pyproject.toml: \\[tool.dkitchen.check\\] names no area"),
    ("[tool.dkitchen]\ncheck = 1", "pyproject.toml: \\[tool.dkitchen.check\\] must be a table"),
    ("[tool.dkitchen.check\n", "pyproject.toml"),
])
def test_bad_pyproject_table_is_refused(repo, capsys, text, error):
    write(repo.root, {"pyproject.toml": text})
    assert check.check(SimpleNamespace(base=repo.base, json=False), config.load(repo.root)) == 2
    assert check.module_map(SimpleNamespace(paths=[]), config.load(repo.root)) == 2
    import re
    assert re.search(error, capsys.readouterr().err)


def test_changing_the_pyproject_table_is_a_guard_change(repo, capsys):
    adopt(repo)
    change(repo, {"pyproject.toml": PYPROJECT + "\n" + TABLE.replace('vendor = ["third_party"]', 'vendor = ["third_party", "pkg/gen"]')})
    code, result = run(repo, capsys)
    assert (code, rules(result)) == (1, ["guard-change"])
    assert result["guard_changes"] == ["pyproject.toml [tool.dkitchen.check]"]


def test_moving_checks_in_force_into_pyproject_is_a_guard_change(repo, capsys):
    change(repo, {"pyproject.toml": PYPROJECT + "\n" + TABLE})
    code, result = run(repo, capsys)
    assert "pyproject.toml [tool.dkitchen.check]" in result["guard_changes"]
    assert "guard-change" in rules(result)


def test_a_split_kitchens_checks_cannot_be_dropped_through_pyproject(repo, capsys, tmp_path, monkeypatch):
    kitchen = replace(config.load(repo.root), root=tmp_path, repo="me/kitchen", code="team/project")
    git(repo.root, "remote", "add", "origin", "https://github.com/team/project.git")
    change(repo, {}, "No kitchen file in the code repo", remove=[".dkitchen.toml"])
    repo.base = git(repo.root, "rev-parse", "HEAD")
    change(repo, {"pyproject.toml": PYPROJECT + "\n" + TABLE.replace("[tool.dkitchen.check]", "[tool.dkitchen.check]\nruff = false"),
                  ".github/workflows/ci.yml": "on: push\n"})
    monkeypatch.chdir(repo.root)
    code = check.check(SimpleNamespace(base=repo.base, json=True), kitchen)
    result = json.loads(capsys.readouterr().out)
    assert code == 1 and "guard-change" in rules(result)
    assert {"pyproject.toml [tool.dkitchen.check]", ".github/workflows/ci.yml"} <= set(result["guard_changes"])


def test_adopting_the_pyproject_table_is_not_a_guard_change(repo, capsys):
    git(repo.root, "rm", "-q", ".dkitchen.toml")
    git(repo.root, "commit", "-q", "-m", "No checks yet")
    repo.base = git(repo.root, "rev-parse", "HEAD")
    change(repo, {"pyproject.toml": PYPROJECT + "\n" + TABLE})
    assert run(repo, capsys)[0] == 0


COMMAND = '\ncommands = [["python", "scripts/check_bad.py"]]\n'
SCRIPT = '"""Fails on the word bad."""\n\nimport sys\n\nsys.exit(0)\n'


@pytest.mark.parametrize("trailer, passes", [
    ("Guard-change: #4 a lesson", False),
    ("Guard-change: #4 a lesson; exit:", False),
    ("Guard-change: #4 a lesson; exit: when the lesson is a lint rule", True),
])
def test_a_new_check_needs_an_exit_in_its_trailer(repo, capsys, trailer, passes):
    change(repo, {"scripts/check_bad.py": SCRIPT, ".dkitchen.toml": KITCHEN + COMMAND}, f"Add a check\n\n{trailer}")
    code, result = run(repo, capsys)
    assert (code, rules(result)) == ((0, []) if passes else (1, ["guard-exit"]))
    assert result["added_guards"] == ["command `python scripts/check_bad.py`", "new file scripts/check_bad.py"]


def test_one_trailer_with_an_exit_is_enough(repo, capsys):
    change(repo, {".github/workflows/lint.yml": "name: lint\n"}, "Add CI\n\nGuard-change: #5 first\n")
    assert rules(run(repo, capsys)[1]) == ["guard-exit"]
    git(repo.root, "commit", "-q", "--allow-empty", "-m",
        "Why\n\nGuard-change: #5 version pins; exit: when upstream pins")
    assert run(repo, capsys)[0] == 0


def test_a_new_workflow_needs_an_exit_but_an_edited_one_does_not(repo, capsys):
    change(repo, {".github/workflows/dkitchen.yml": "name: edited\n"}, "Edit CI\n\nGuard-change: #5 tweak")
    code, result = run(repo, capsys)
    assert (code, result["added_guards"]) == (0, [])
    change(repo, {".github/workflows/extra.yml": "name: extra\n"}, "Add CI")
    assert rules(run(repo, capsys)[1]) == ["guard-exit"]


def test_turning_a_switch_on_needs_an_exit(repo, capsys):
    change(repo, {".dkitchen.toml": KITCHEN + "imports = false\n"}, "Off\n\nGuard-change: #5 cleanup first")
    repo.base = git(repo.root, "rev-parse", "HEAD")
    change(repo, {".dkitchen.toml": KITCHEN + "imports = true\n"}, "On\n\nGuard-change: #6 back on")
    code, result = run(repo, capsys)
    assert (code, rules(result), result["added_guards"]) == (1, ["guard-exit"], ["imports switched on"])


def test_loosening_or_removing_a_check_needs_no_exit(repo, capsys):
    change(repo, {"scripts/check_bad.py": SCRIPT, ".dkitchen.toml": KITCHEN + COMMAND},
           "Add\n\nGuard-change: #4 a lesson; exit: when it is a lint rule")
    repo.base = git(repo.root, "rev-parse", "HEAD")
    change(repo, {".dkitchen.toml": KITCHEN + "ruff = false\n"}, "Drop it\n\nGuard-change: #7 the lesson is moot",
           remove=["scripts/check_bad.py"])
    code, result = run(repo, capsys)
    assert (code, result["added_guards"]) == (0, [])


def test_a_command_moved_into_pyproject_is_not_new(repo, capsys):
    change(repo, {"scripts/check_bad.py": SCRIPT, ".dkitchen.toml": KITCHEN + COMMAND},
           "Add\n\nGuard-change: #4 a lesson; exit: when it is a lint rule")
    repo.base = git(repo.root, "rev-parse", "HEAD")
    change(repo, {"pyproject.toml": PYPROJECT + "\n" + TABLE + COMMAND}, "Move\n\nGuard-change: #8 team adopts it")
    git(repo.root, "rm", "-q", ".dkitchen.toml")
    git(repo.root, "commit", "-q", "-m", "Drop the kitchen copy")
    code, result = run(repo, capsys)
    assert (code, result["added_guards"]) == (0, [])


RULES = {"AGENTS.md": "a" * 100, "docs/agents/roles.md": "b" * 300, "docs/agents/deep/more.md": "c" * 50,
         ".agents/skills/s/SKILL.md": "d" * 20, ".claude/skills/t/SKILL.md": "e" * 10,
         ".claude/CLAUDE.md": "f" * 5, "docs/agents/notes.txt": "x" * 9999}


def cap(repo, line):
    """Set a cap in the kitchen's [check] on the base the change is compared with."""
    change(repo, {".dkitchen.toml": KITCHEN + line + "\n"}, "Set the cap\n\nGuard-change: #9 cap the rules")
    repo.base = git(repo.root, "rev-parse", "HEAD")


def test_rule_bytes_are_listed_whatever_the_caps(repo, capsys):
    history = {"docs/agents/improve-kitchen-history.md": "h" * 5000}
    change(repo, {**RULES, **history})
    code, result = run(repo, capsys)
    assert code == 0
    assert result["rule_bytes"] == {"files": {"AGENTS.md": 100, ".agents/skills/s/SKILL.md": 20,
                                              ".claude/CLAUDE.md": 5, ".claude/skills/t/SKILL.md": 10,
                                              "docs/agents/deep/more.md": 50, "docs/agents/roles.md": 300},
                                    "total": 485}


def test_rule_bytes_are_utf8_bytes_not_characters(repo, capsys):
    cap(repo, "rule_bytes_file = 10")
    change(repo, {"AGENTS.md": "規則規則"})
    code, result = run(repo, capsys)
    assert (code, rules(result)) == (1, ["rule-size"]) and result["rule_bytes"]["total"] == 12


def test_a_rule_file_over_its_cap_fails_and_says_what_to_do(repo, capsys):
    cap(repo, "rule_bytes_file = 200")
    change(repo, RULES)
    code, result = run(repo, capsys)
    [item] = result["findings"]
    assert (code, item["file"], item["rule"]) == (1, "docs/agents/roles.md", "rule-size")
    assert all(part in item["message"] for part in ("300 bytes", "200-byte", "retire text of equal size"))


def test_the_rule_total_over_its_cap_fails(repo, capsys):
    cap(repo, "rule_bytes_total = 400")
    change(repo, RULES)
    code, result = run(repo, capsys)
    [item] = result["findings"]
    assert (code, item["file"], item["rule"]) == (1, ".", "rule-size")
    assert "485 bytes" in item["message"] and "400-byte" in item["message"]


def test_the_improve_history_does_not_count_and_caps_at_the_limit_pass(repo, capsys):
    cap(repo, "rule_bytes_total = 485\nrule_bytes_file = 300")
    change(repo, {**RULES, "docs/agents/improve-kitchen-history.md": "h" * 9000})
    assert run(repo, capsys)[0] == 0


def test_the_caps_work_from_the_pyproject_table(repo, capsys):
    adopt(repo, TABLE + "rule_bytes_total = 50\n")
    change(repo, {"AGENTS.md": "a" * 51})
    assert rules(run(repo, capsys)[1]) == ["rule-size"]


def test_raising_a_rule_cap_is_a_guard_change(repo, capsys):
    change(repo, {".dkitchen.toml": KITCHEN + "rule_bytes_total = 100\n"}, "Cap\n\nGuard-change: #9 start")
    repo.base = git(repo.root, "rev-parse", "HEAD")
    change(repo, {".dkitchen.toml": KITCHEN + "rule_bytes_total = 200\n"})
    code, result = run(repo, capsys)
    assert (code, rules(result), result["added_guards"]) == (1, ["guard-change"], [])


@pytest.mark.parametrize("source", [
    "",
    "   \n# comment\n",
    '"""Hello world."""\nx = 1\n',
    '"""hello\tworld"""\n',
    '# comment\n\n"""\n  First line.\n  Second.\n"""\n',
    '"""doc"""; x = 1\n',
    '"a" "b"\n',
    '"a" \\\n"b"\n',
    '("paren " "doc")\n',
    '"a" + "b"\n',
    '"a".strip()\n',
    '"a", "b"\n',
    'b"bytes"\n',
    'f"fstring"\n',
    'r"raw\\nline"\n',
    'u"unicode"\n',
    '   """indented"""\n',
    '"""unclosed\n',
    'def f():\n    """not module"""\n',
    '"""   \n  """\n',
])
def test_docstring_line_matches_ast_parse(source):
    assert check.docstring_line(source) == check._docstring_line_ast(source)


def test_docstring_line_avoids_ast_parse_for_standard_docstrings(monkeypatch):
    monkeypatch.setattr(check, "_docstring_line_ast", lambda *a, **kw: pytest.fail("must not fall back to ast.parse"))
    assert check.docstring_line('# header\n"""Fast docstring.\n\nMore.\n"""\ndef f():\n    return 1\n') == "Fast docstring."
    assert check.docstring_line("import os\nx = 1\n") is None


def test_check_deduplicates_git_calls_and_runs_tools_concurrently_in_order(tmp_path, monkeypatch, capsys):
    import threading

    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.email", "test@example.com")
    git(root, "config", "user.name", "Test")
    write(root, {
        ".dkitchen.toml": KITCHEN + 'ruff = false\nimports = false\ncommands = [["tool-a"], ["tool-b"]]\n',
        "pkg/__init__.py": '"""Pkg."""\n',
        "pkg/core.py": '"""Core."""\n',
    })
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "Init")
    base = git(root, "rev-parse", "HEAD")
    write(root, {"pkg/core.py": '"""Core updated."""\n', "pkg/new_mod.py": '"""New."""\n'})
    git(root, "add", "pkg/new_mod.py")
    write(root, {"pkg/untracked_mod.py": '"""Untracked."""\n'})

    git_calls = []
    real_git = check.git
    monkeypatch.setattr(check, "git", lambda r, *a: git_calls.append(a) or real_git(r, *a))

    barrier = threading.Barrier(2, timeout=2.0)

    def fake_run_tool(r, rule, argv, table="[check]"):
        barrier.wait()
        return check.finding(".", rule, f"ran {argv[0]}")

    monkeypatch.setattr(check, "run_tool", fake_run_tool)

    code = check.check(SimpleNamespace(base=base, json=True), config.load(root))
    result = json.loads(capsys.readouterr().out)
    assert code == 1
    assert [item["message"] for item in result["findings"]] == ["ran tool-a", "ran tool-b"]
    assert sum(1 for args in git_calls if args[:2] == ("ls-files", "--others")) == 1
    assert sum(1 for args in git_calls if args[:1] == ("diff",)) == 1
    assert sum(1 for args in git_calls if args[:1] == ("ls-tree",)) == 0
    assert sum(1 for args in git_calls if args == ("ls-files", "-z")) == 0


def test_layout_uses_ast_docstring_for_syntax_error_after_docstring(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.email", "test@example.com")
    git(root, "config", "user.name", "Test")
    write(root, {".dkitchen.toml": KITCHEN, "pkg/__init__.py": '"""Pkg."""\n'})
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "Init")
    base = git(root, "rev-parse", "HEAD")

    broken = '"""Leading docstring."""\ndef broken(:\n'
    write(root, {"pkg/broken.py": broken})
    assert check.docstring_line(broken) == "Leading docstring."
    assert check._docstring_line_ast(broken) is None
    findings = check.layout(root, base, config.load(root).check)
    assert [(item["file"], item["rule"]) for item in findings] == [("pkg/broken.py", "module-docstring")]


