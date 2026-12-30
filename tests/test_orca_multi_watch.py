"""One ticket stream with PRs and jobs from several code repositories."""

import json
from types import SimpleNamespace

import pytest

from dkitchen import watch
from dkitchen.config import Config

SINCE = "2025-01-01T00:00:00Z"


@pytest.fixture
def kitchen(tmp_path, monkeypatch):
    monkeypatch.setattr(watch, "gh", lambda path: pytest.fail(f"unexpected GitHub request {path}"))
    monkeypatch.setattr(watch, "VIEWER", ["me"])
    return Config(root=tmp_path / "main", repo="me/main", code_repositories=("me/main", "org/lib", "org/tool"),
                  code_roots=(("org/lib", tmp_path / "lib"), ("org/tool", tmp_path / "tool")))


@pytest.mark.parametrize("owner", ["123Dev", "123"])
def test_qualified_pr_with_numeric_owner_prefix(tmp_path, owner):
    code = f"{owner}/lib"
    config = Config(root=tmp_path, repo="me/main", code_repositories=("me/main", code))
    waiting = f"PR {code}#7 and PR #8已完成"
    assert set(watch._named_code_prs(waiting, config)) == {("me/main", 8), (code, 7)}
    assert watch.waiting_tickets(waiting) == set()


def test_finished_prs_keep_same_number_in_different_repos_distinct(kitchen, monkeypatch):
    payloads = {
        "repos/me/main/pulls/7": {"state": "closed", "body": "Fixes #42", "merged_at": SINCE},
        "repos/org/lib/pulls/7": {"state": "open"},
        "repos/org/lib/pulls/8": {"state": "closed"},
        "repos/org/tool/pulls/8": {"state": "closed"},
        "repos/me/main/issues/42": {"number": 42, "body": "PR: Org/Lib#8", "comments": 0},
    }
    monkeypatch.setattr(watch, "gh", payloads.__getitem__)
    cache = {}
    # Even when watch starts in a linked checkout, bare PR numbers refer to the primary.
    selected = kitchen.for_code("org/lib")

    def finished(wait):
        return watch.finished_prs(wait, 42, selected, kitchen.repo, cache)

    with watch.poll_scope():
        assert finished("PR #7 and PR org/lib#7") == (set(), "PR me/main#7 merged")
        assert kitchen.roles.verifier in finished("PR #7 and https://github.com/org/lib/pull/8")[0]
        assert finished("PR org/tool#8") == (set(), "PR org/tool#8 closed")


def test_pr_wakes_and_waits_qualify_each_repo_even_with_the_same_head(kitchen, monkeypatch, capsys):
    def prs(view, code, skip):
        assert view.code_repo() == code
        if 7 in skip:
            return []
        return [{"ticket": 7, "head": "abc", "kind": "ready", "role": view.roles.orchestrator, "summary": "ready",
                 "minutes": 60, "created_at": SINCE, "url": f"https://github.com/{code}/pull/7"}]

    monkeypatch.setattr(watch, "pr_waits", prs)
    found, pending = watch.pr_wakes(kitchen, kitchen.repo, None, {"org/lib#7:abc:ready"}, {}, {7})
    assert set(pending) == {"org/lib#7:abc:ready", "org/tool#7:abc:ready"}
    assert [key for _, _, key in found] == ["org/tool#7:abc:ready"]
    assert found[0][1].startswith("PR org/tool#7 ready")
    monkeypatch.setattr(watch, "unanswered_waits", lambda *args, **kwargs: [])
    monkeypatch.setattr(watch.github, "format_rate_limit_summary", lambda: "")
    watch.waits(SimpleNamespace(role=None, minutes=0, stalled_hours=0, json=True), kitchen)
    assert [row["ref"] for row in json.loads(capsys.readouterr().out)] == ["me/main#7", "org/lib#7", "org/tool#7"]


def test_separate_kitchen_uses_the_primary_code_repo_for_bare_numbers(tmp_path, monkeypatch):
    config = Config(root=tmp_path, repo="me/kitchen", code="org/lib", code_repositories=("org/lib", "org/tool"))
    payloads = {
        "repos/org/lib/pulls/7": {"state": "closed"},
        "repos/org/tool/pulls/7": {"state": "open"},
        "repos/me/kitchen/issues/42": {"number": 42, "body": "PR: org/lib#7", "comments": 0},
    }
    monkeypatch.setattr(watch, "gh", payloads.__getitem__)
    wait = f"{config.roles.verifier} PR #7; {config.roles.orchestrator} PR org/tool#7"
    cache = {}
    assert watch._pr_wait_status(wait, config.roles.verifier, 42, config, config.repo, cache) == (True, "")
    assert watch._pr_wait_status(wait, config.roles.orchestrator, 42, config, config.repo, cache) == (False, "")


def test_stalled_drafts_scope_ticket_skips_and_authors_to_each_repo(kitchen, monkeypatch):
    def gh(path):
        assert "/pulls?state=open" in path
        return [{"number": n, "draft": True, "user": {"login": login}, "title": "draft", "updated_at": SINCE,
                 "html_url": "url"} for n, login in [(7, "me"), (8, "alice")]]

    queried = []
    monkeypatch.setattr(watch, "open_issues", lambda repo: queried.append(repo) or [])
    monkeypatch.setattr(watch, "gh", gh)
    found, keys = watch.stalled_wakes(kitchen, kitchen.repo, kitchen.root, 1, {"PR org/lib#7": watch.now()}, {7})
    assert keys == {"PR me/main#8", "PR org/lib#7", "PR org/tool#7"}
    assert {key for _, _, key in found} == {"PR me/main#8", "PR org/tool#7"}
    assert queried == [kitchen.repo]


def test_collect_reads_kitchen_once_and_comments_from_all_linked_repos(kitchen, monkeypatch):
    queried = []

    def gh(path):
        queried.append(path)
        if "me/main/pulls?state=all" in path:
            return [{"number": 7, "created_at": SINCE, "title": "fix", "html_url": "url"}]
        if "/issues/comments?" not in path:
            return []
        repo = path.removeprefix("repos/").split("/issues/")[0]
        body = "Please review" if repo != kitchen.repo else (
            "Status: in progress\nWaiting on: none\n\nPR: org/Lib#7\nPR: other/app#7\n\nCodex session: t")
        return [{"body": body, "created_at": SINCE, "updated_at": SINCE, "user": {"login": "alice"},
                 "issue_url": f"https://api.github.com/repos/{repo}/issues/7", "html_url": f"https://github.com/{repo}"}]

    monkeypatch.setattr(watch, "gh", gh)
    monkeypatch.setattr(watch, "issue_author", lambda repo, number: "me")
    lines = [line for _, line, wakes in watch.collect(kitchen, kitchen.repo, SINCE, SINCE, set(), set()) if wakes]
    assert len(lines) == 4
    assert any("PR me/main#7 opened" in line for line in lines)
    assert any("PR org/Lib#7 opened, recorded on #7" in line for line in lines)
    for repo in ("org/lib", "org/tool"):
        assert any(f"{repo}#7 code repo comment by @alice" in line for line in lines)
    assert sum("me/main/issues/comments?" in path for path in queried) == 1
    assert all("me/main" in path for path in queried if "issues?state=open" in path)


def test_registered_jobs_include_all_linked_worktrees(kitchen, monkeypatch, tmp_path):
    monkeypatch.setattr(watch, "_main_checkout", lambda path: tmp_path / path.name.removesuffix("-worktree"))
    selected = kitchen.for_code("org/tool")
    for root in ("main", "lib", "tool"):
        assert watch.own_run({"cwd": str(tmp_path / f"{root}-worktree")}, selected)
    assert not watch.own_run({"cwd": str(tmp_path / "other-worktree")}, selected)
