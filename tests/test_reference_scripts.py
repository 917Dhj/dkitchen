"""The setup skill's reference repo scripts, loaded from their files as an installed repo would run them."""
import json
import os
import shlex
import subprocess
import sys
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills/build-team/scripts"
RENDER = ROOT / "kitchen/render.py"


def load(name):
    spec = spec_from_file_location(name, SCRIPTS / f"{name}.py")
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


review_pr, check_requests, check_prompt_in_issue, check_disk = (
    load(name) for name in ("review_pr", "check_requests", "check_prompt_in_issue", "check_disk"))


@pytest.mark.parametrize("name", ["review_pr", "check_requests", "check_prompt_in_issue", "check_disk"])
def test_scripts_print_help(name):
    result = subprocess.run([sys.executable, str(SCRIPTS / f"{name}.py"), "--help"], capture_output=True, text=True)
    assert result.returncode == 0 and "usage:" in result.stdout


def test_disk_check_refuses_below_reserve_and_writes_receipt(tmp_path, monkeypatch):
    receipt = tmp_path / "receipt.json"
    monkeypatch.setenv("DING_PREFLIGHT_RECEIPT", str(receipt))
    assert check_disk.main(["--reserve-gb", "0", str(tmp_path)]) == 0
    assert check_disk.main(["--reserve-gb", "1e12", str(tmp_path)]) == 1
    saved = json.loads(receipt.read_text())
    assert saved["disks"][0]["path"] == str(tmp_path) and "below the" in saved["problems"][0]


def test_disk_check_refuses_a_real_outputs_folder_but_not_a_symlink(tmp_path, monkeypatch):
    monkeypatch.delenv("DING_PREFLIGHT_RECEIPT", raising=False)
    monkeypatch.setenv("DING_LAUNCH_CWD", str(tmp_path))
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    runs = tmp_path.parent / f"{tmp_path.name}-runs"
    runs.mkdir()
    (tmp_path / "outputs").symlink_to(runs)
    assert check_disk.main(["--reserve-gb", "0", "--outputs", "outputs"]) == 0
    (tmp_path / "outputs").unlink()
    (tmp_path / "outputs").mkdir()
    assert check_disk.main(["--reserve-gb", "0", "--outputs", "outputs"]) == 1


def test_added_lines_warn_only_for_paths_and_new_nested_prompts():
    diff = '''diff --git a/example.py b/example.py
--- a/example.py
+++ b/example.py
@@ -2,2 +2,6 @@
-old = "/data/removed"
+path = Path(r"/data/new")
+home = f'/home/{user}'
+# ignored = "/root/comment"
+url = "https://example.test/tmp/x"
+text = 'The path is "/opt/embedded"'
 kept = "/tmp/unchanged"
'''
    diff += '''diff --git a/pkg/prompts/new.md b/pkg/prompts/new.md
new file mode 100644
--- /dev/null
+++ b/pkg/prompts/new.md
@@ -0,0 +1 @@
+hello
'''
    diff += '''diff --git a/prompts/ok.md b/prompts/ok.md
new file mode 100644
--- /dev/null
+++ b/prompts/ok.md
@@ -0,0 +1 @@
+hello
'''
    warnings = review_pr.added_line_warnings(diff)
    assert [warning.split(":")[0] for warning in warnings] == ["example.py", "example.py", "pkg/prompts/new.md"]
    assert warnings[0].startswith("example.py:2: hard-coded absolute path")


def test_added_path_with_spaces_and_patch_tab():
    diff = 'diff --git a/has space.py b/has space.py\n+++ b/has space.py\t\n@@ -0,0 +1 @@\n+path = "/tmp/new"\n'
    assert review_pr.added_line_warnings(diff) == ['has space.py:1: hard-coded absolute path "/tmp/new"']


def test_removed_names_still_imported_are_reported():
    before = "DATA = 1\nKEPT = 2\ndef gone(): pass\n"
    removed = {"pkg.paths": review_pr.top_level_names(before) - review_pr.top_level_names("KEPT = 2\n"), "pkg.dead": None}
    sources = {"pkg/user.py": "from .paths import DATA, KEPT\nfrom pkg import dead\n",
               "docs/report.py": "from pkg.paths import gone\nimport pkg.dead\nfrom pkg.paths import KEPT\n"}
    assert review_pr.broken_imports(removed, sources) == [
        "docs/report.py:1: imports the deleted pkg.paths.gone", "docs/report.py:2: imports the deleted pkg.dead",
        "pkg/user.py:1: imports the deleted pkg.paths.DATA", "pkg/user.py:2: imports the deleted pkg.dead"]


def test_unrun_tests_and_closing_keywords_are_reported():
    assert review_pr.unrun_tests_warning(5, "no tests ran in 0.01s") is not None
    assert review_pr.unrun_tests_warning(0, "3 skipped in 0.02s") is not None
    assert review_pr.unrun_tests_warning(0, "2 passed, 1 skipped in 0.02s") is None
    assert review_pr.unrun_tests_warning(1, "1 failed in 0.02s") is None
    body = "Report for the C step.\n\nCloses #165 and fixes: #7; see #99.\nResolved https://github.com/o/r/issues/12"
    assert review_pr.closing_references(body, "refs #3") == ["#7", "#12", "#165"]


def test_guard_change_trailers_are_listed_as_written():
    log = "Tighten the check\n\nGuard-change: #12 stop version copies\n\nOther\nGuard-change:\nnot a Guard-change: #1 x\n"
    assert review_pr.guard_trailers(log) == ["#12 stop version copies"]


def test_request_check_reports_rendering_slips_and_missing_prompt():
    request = {"messages": [{"role": "system", "content": "Answer the question."},
                            {"role": "user", "content": [{"type": "text", "text": '" Okay."\nWow.'},
                                                         {"type": "image_url", "image_url": {"url": "frame.jpg"}}]}]}
    names = [name for name, _ in check_requests.check(request, ["Answer the {thing}.", "Missing {x} text"], [], ["Wow"])]
    assert names == ["whitespace inside quotes", "missing prompt text", "text the model must not see"]
    clean = {"messages": [{"role": "user", "content": 'C1: "Okay."\n    voice: calm'}]}
    assert check_requests.check(clean, [], [], []) == []
    assert check_requests.check({**clean, "ground_truth": "A"}, [], [], []) == [("answer field in the request", "/ground_truth")]


def test_paragraphs_preserve_leading_space_and_match_one_source():
    prompt = "First line  \n  indented\t\n \t\nSecond\nline\n\nMissing\n"
    result = check_prompt_in_issue.paragraph_matches(prompt, ["First line\n  indented\nSecond", "line", "Second  \nline\t"])
    assert result == [("First line\n  indented", 0), ("Second\nline", 2), ("Missing", None)]
    assert check_prompt_in_issue.paragraph_matches("  leading", ["leading"]) == [("  leading", None)]
    assert check_prompt_in_issue.paragraph_matches("", ["anything"]) == []


def test_render_keeps_chosen_modules_and_leaves_no_markers(tmp_path):
    spec = spec_from_file_location("render", RENDER)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    text = ("Lead.\n\n<!-- module:run-budgets -->\n- budget\n<!-- /module:run-budgets -->\n- always\n"
            "Stop when<!-- module:model-text --> text changes,<!-- /module:model-text --> or scope changes.\n")
    assert module.render(text, {"run-budgets"}) == "Lead.\n\n- budget\n- always\nStop when or scope changes.\n"
    assert module.render(text, {"model-text"}) == "Lead.\n\n- always\nStop when text changes, or scope changes.\n"
    with pytest.raises(ValueError, match="unknown module"):
        module.render("<!-- module:nope -->x<!-- /module:nope -->", set())
    with pytest.raises(ValueError, match="unbalanced"):
        module.render("<!-- module:run-budgets -->x", {"run-budgets"})


@pytest.mark.parametrize("templates, modules", [("team", ""), ("team,night", "run-budgets,model-text"),
                                                ("team,night", ""), ("team,repo,runner", ""), ("team", "split"),
                                                ("team,repo,runner,night", "run-budgets,model-text,split,shared")])
def test_rendered_kitchen_has_no_markers_and_no_broken_links(tmp_path, templates, modules):
    import re
    out = tmp_path / "docs/agents"
    result = subprocess.run([sys.executable, str(RENDER), "--templates", templates, "--modules", modules, "--out", str(out)],
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert "## AGENTS.md" in result.stdout and "## CLAUDE.md" in result.stdout and "## GEMINI.md" in result.stdout
    assert "module:" not in result.stdout
    agents_section = result.stdout.split("## AGENTS.md", 1)[1].split("## CLAUDE.md", 1)[0]
    claude_section = result.stdout.split("## CLAUDE.md", 1)[1].split("## GEMINI.md", 1)[0]
    gemini_section = result.stdout.split("## GEMINI.md", 1)[1]
    assert "**Watch**:" not in agents_section and "**Inbox**:" not in agents_section and "Execution boundaries" not in agents_section
    # The watch also reads the session's inbox, so standing roles get no separate inbox rule.
    assert "@AGENTS.md" in claude_section and "**Watch**:" in claude_section and "**Inbox**:" not in claude_section
    assert "@AGENTS.md" not in gemini_section and "**Watch**:" in gemini_section and "**Inbox**:" not in gemini_section
    for path in out.glob("*.md"):
        text = path.read_text()
        assert "module:" not in text, path
        for link in re.findall(r"\]\(([\w.-]+\.md)(?:#[\w-]+)?\)", text):
            assert (out / link).exists(), (path, link)


def anchors(path):
    """GitHub heading anchors of a Markdown file."""
    import re
    slugs = set()
    for heading in re.findall(r"^#{1,6} (.+)$", path.read_text(encoding="utf-8"), flags=re.M):
        slugs.add(re.sub(r"[^\w\- ]", "", heading.strip().lower()).replace(" ", "-"))
    return slugs


def test_skill_and_kitchen_links_resolve():
    import re
    sources = [*ROOT.glob("skills/*/SKILL.md"), *ROOT.glob("kitchen/**/*.md")]
    assert len(sources) > 10
    for source in sources:
        text = re.sub(r"```.*?```", "", source.read_text(encoding="utf-8"), flags=re.S)
        for target, anchor in re.findall(r"\]\((?!https?:|#|docs/agents/)([^)\s#]+)(?:#([\w-]+))?\)", text):
            path = (source.parent / target).resolve()
            if not path.exists() and source.parent.parent.name == "kitchen":
                # templates link to each other by installed name; installed, every folder lands in docs/agents/
                path = next(iter(sorted(source.parents[1].glob(f"*/{target}"))), path)
            assert path.exists(), (source, target)
            if anchor and path.suffix == ".md":
                assert anchor in anchors(path), (source, target, anchor)


def test_plugin_lists_every_skill_under_its_own_name():
    import json
    import re
    listed = json.loads((ROOT / ".claude-plugin/plugin.json").read_text())["skills"]
    folders = sorted(f"./skills/{path.parent.name}" for path in ROOT.glob("skills/*/SKILL.md"))
    assert sorted(listed) == folders
    for folder in folders:
        text = (ROOT / folder / "SKILL.md").read_text(encoding="utf-8")
        assert re.search(rf"^name: {re.escape(folder.rsplit('/', 1)[1])}$", text, flags=re.M), folder
    version = re.search(r'^version = "(.+)"$', (ROOT / "pyproject.toml").read_text(), flags=re.M).group(1)
    assert json.loads((ROOT / ".claude-plugin/plugin.json").read_text())["version"] == version
    agy_manifest = json.loads((ROOT / ".antigravity-plugin/plugin.json").read_text())
    assert agy_manifest["name"] == "dkitchen"
    assert agy_manifest["version"] == version
    assert agy_manifest["description"].strip()
    assert (ROOT / agy_manifest["logo"]).is_file()
    assert 1 <= len(agy_manifest.get("suggestedPrompts", [])) <= 3


ORCA_WATCH = "ding watch --via orca-bot --for Designer --until-ready --generation 1"


def agy_watch_hook(command, *, session="fixture", tool="run_command", **args):
    config = json.loads((ROOT / "hooks.json").read_text())
    entry, = config["dkitchen"]["PreToolUse"]
    hook, = entry["hooks"]
    assert entry["matcher"] == "^run_command$" and hook["type"] == "command"
    env = {"PATH": os.environ["PATH"]}
    if session is not None:
        env["ORCA_AGENT_SESSION_ID"] = session
    event = {"toolCall": {"name": tool, "args": {"CommandLine": command, "WaitMsBeforeAsync": 1800, **args}}}
    result = subprocess.run(shlex.split(hook["command"]), cwd=ROOT, env=env, input=json.dumps(event),
                            stdout=subprocess.PIPE, text=True, check=True, timeout=hook["timeout"])
    return json.loads(result.stdout)


def test_agy_watch_hook_arms_bare_home_watch():
    assert agy_watch_hook("ding watch", IsDaemon=False) == {
        "decision": "allow", "overwrite": {"IsDaemon": True, "WaitMsBeforeAsync": 500},
    }


@pytest.mark.parametrize("role, args", [
    ("Designer", {}), ("总设计（训练）", {"IsDaemon": False}), ("'Training designer'", {}),
])
def test_agy_watch_hook_sets_daemon_mode(role, args):
    assert agy_watch_hook(ORCA_WATCH.replace("Designer", role), **args) == {
        "decision": "allow", "overwrite": {"IsDaemon": True, "WaitMsBeforeAsync": 500},
    }


@pytest.mark.parametrize("context", [{"session": None}, {"session": "  "}, {"tool": "other"}])
def test_agy_watch_hook_requires_orca_run_command(context):
    assert agy_watch_hook("ding watch", **context) == {"decision": "allow"}
    assert agy_watch_hook(ORCA_WATCH, **context) == {"decision": "allow"}


@pytest.mark.parametrize("command", [
    "ding inbox", "ding watch && true", "cd repo && ding watch", "ding watch --background",
    "echo hello", "ding watch --for Designer", "ding watch --via orca-bot --for Designer --background",
    ORCA_WATCH + " --stop", ORCA_WATCH.replace("Designer", "--help"), ORCA_WATCH.replace("Designer", "$ROLE"),
    ORCA_WATCH.replace("--generation 1", "--generation 0"), "cd repo && " + ORCA_WATCH,
    ORCA_WATCH + "; echo done", ORCA_WATCH + "\ntrue", ORCA_WATCH + " | cat", ORCA_WATCH + " >out", ORCA_WATCH + " &",
])
def test_agy_watch_hook_leaves_other_commands_unchanged(command):
    assert agy_watch_hook(command) == {"decision": "allow"}


def test_rendering_every_folder_installs_every_template_once(tmp_path):
    import re
    out = tmp_path / "docs/agents"
    result = subprocess.run([sys.executable, str(RENDER), "--templates", "team,repo,runner,night", "--modules", "run-budgets,model-text",
                             "--out", str(out)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    templates = sorted(path.name for path in ROOT.glob("kitchen/*/*.md"))
    assert sorted(path.name for path in out.glob("*.md")) == templates
    for path in out.glob("*.md"):
        for target, anchor in re.findall(r"\]\(([\w.-]+\.md)(?:#([\w-]+))?\)", path.read_text()):
            assert (out / target).exists(), (path.name, target)
            if anchor:
                assert anchor in anchors(out / target), (path.name, target, anchor)
    for line in re.findall(r"\(docs/agents/([\w.-]+\.md)", result.stdout):
        assert (out / line).exists(), line


def test_pointer_blocks_follow_the_installed_files(tmp_path):
    out = tmp_path / "docs/agents"
    team = subprocess.run([sys.executable, str(RENDER), "--templates", "team", "--out", str(out)], capture_output=True, text=True)
    assert team.returncode == 0 and "unattended.md" not in team.stdout and "watch.md" in team.stdout
    night = subprocess.run([sys.executable, str(RENDER), "--templates", "night", "--out", str(out)], capture_output=True, text=True)
    assert night.returncode == 0 and "unattended.md#night-orders" in night.stdout and "roles.md" in night.stdout
    assert "runner.md" not in night.stdout
    runner = subprocess.run([sys.executable, str(RENDER), "--templates", "runner", "--out", str(out)], capture_output=True, text=True)
    assert runner.returncode == 0 and "docs/agents/runner.md" in runner.stdout and "unattended.md" in runner.stdout
    alone = subprocess.run([sys.executable, str(RENDER), "--templates", "team", "--modules", "nope", "--out", str(out)],
                           capture_output=True, text=True)
    assert alone.returncode == 2 and "unknown modules" in alone.stderr


def test_split_and_shared_text_follows_the_modules(tmp_path):
    def run(modules, out):
        return subprocess.run([sys.executable, str(RENDER), "--templates", "team", "--modules", modules, "--out", str(out)],
                              capture_output=True, text=True)
    single, split, shared = (tmp_path / name for name in ("single", "split", "shared"))
    assert run("", single).returncode == run("split", split).returncode == run("split,shared", shared).returncode == 0
    for name in ("contributing.md", "issue-tracker.md", "roles.md", "reviewing.md", "watch.md"):
        assert "code repo" not in (single / name).read_text() or name == "contributing.md", name
    assert "## Two repos" not in (single / "contributing.md").read_text()
    assert "## Two repos" in (split / "contributing.md").read_text()
    assert "Others work in this repo" not in (split / "contributing.md").read_text()
    assert "Others work in this repo" in (shared / "contributing.md").read_text()
    assert "Code issue: <the code repo issue" in (split / "issue-tracker.md").read_text()
    assert "the team merges" in (shared / "reviewing.md").read_text()
    blocks = run("split", split).stdout
    assert "**Code repo**: the work lands in the code repo" in blocks and "a code issue, or a reply" in blocks
    assert "**Code repo**" not in run("", single).stdout
    alone = run("shared", tmp_path / "alone")
    assert alone.returncode == 2 and "shared needs split" in alone.stderr
