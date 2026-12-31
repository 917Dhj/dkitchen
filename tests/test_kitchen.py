from datetime import datetime, timedelta, timezone
import contextlib
import fcntl
import hashlib
import json
import re
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from dkitchen import config, ding, github, night, orchestrate, refs, rule, ticket, watch


CHINESE = """
repo = "o/r"

[roles]
orchestrator = "总编排"
designer = "总设计"
verifier = "核查"
executor = "执行者"
user = "用户"
separator = "："

[status]
fields = ["状态", "在等", "关键数字", "下一步"]
in_progress = "进行中"
waiting_on_design = "等设计"
blocked = "阻塞"
done = "完成"
none = "无"

[log]
issue = 246
pending = "待用户决定"
"""


def settings(tmp_path, text=None):
    if text is not None:
        (tmp_path / config.FILE).write_text(text, encoding="utf-8")
    return config.load(tmp_path)


def test_defaults_without_a_config_file(tmp_path):
    loaded = settings(tmp_path)
    assert loaded.root == tmp_path and loaded.repo is None
    assert loaded.status.fields == ("Status", "Waiting on", "Key numbers", "Next")
    assert loaded.roles.signature(loaded.roles.orchestrator) == "Orchestrator: "


def test_config_file_sets_the_vocabulary(tmp_path):
    loaded = settings(tmp_path, CHINESE)
    assert loaded.repository() == "o/r"
    assert loaded.status.fields == ("状态", "在等", "关键数字", "下一步")
    assert loaded.roles.signature(loaded.roles.orchestrator) == "总编排："
    assert loaded.log.issue == 246


BAD_CONFIGS = [
    ("colour = 1", "unknown keys: colour"),
    ("[status]\nfeilds = ['A']", r"unknown keys in \[status\]: feilds"),
    ('[status]\npending_merge = "Pending merge"', r"unknown keys in \[status\]: pending_merge"),
    ("[status]\nfields = []", "nonempty list"),
    ("[log]\nissue = 0", "positive issue number"),
    ("[roles]\ndesigner = ''", "nonempty string"),
    ("repo = 'not a repo'", "owner/name"),
    ("[status", "dkitchen.toml"),
    *((f"[sessions]\nname = {json.dumps(template)}", error) for template, error in [
        ("", "nonempty string"),
        ("{issue} {title}", r"uses \{title\}; use only \{issue\}, \{name\}, \{repo\}"),
        ("{} {name}", r"uses \{\}"),
        ("{name.upper}", r"uses \{name.upper\}"),
        ("{name!r}", "without a conversion"),
        ("{name", "not a valid template"),
        ("{name:d}", "not a valid template"),
        ("{issue:{name}}", "nested field"),
    ]),
    *((f"[merge]\nrequired_checks = {value}", "required_checks must be a list of nonempty check names")
      for value in ['"ci"', '[1]', '[""]', '["   "]', 'false']),
    *((f"[merge]\nrefresh = {value}", "refresh must be one command line or an empty string")
      for value in ['1', '"   "', '"a \'b"', '"a\\nb"', '["a"]']),
    *((f"[merge]\nreview_check = {value}", "review_check") for value in ['true', '" "']),
    *((f"[merge]\n{text}", "must be one line holding {sha} once")
      for text in ['review_pass = "Reviewed: pass"', 'review_pass = "{sha}"', 'review_changes = "a {sha} {sha}"',
                   'review_pass = "a\\n{sha}"', 'review_pass = 1']),
    *((text, r"\[night\]") for text in ['[night]\nheading = ""', '[night]\nclosed = "line\\nline"', '[night]\nunknown = "x"']),
    ("[rule]\ntypes = []", "types must be a nonempty list"),
    ("[rule]\nnotify = 'no link'", "holding {url}"),
    ("[rule]\nnotify = '{url} {oops}'", "not a valid template"),
    ("[rule]\nnotify_types = 'actionable'", "notify_types must be a list"),
    ("[rule]\nnotify_types = ['urgent']", "notify_types urgent must be among types"),
    *((f"[rule]\nsignatures = {value}", r"\[rule\] signatures must be a nonempty list")
      for value in ['[]', '[1]', '["Designer: ", false]', '[""]', '["   "]', '"Designer: "']),
    ("[review]\nnotify = '{url}'", "holding {url} and {verdict}"),
    ("[review]\nnotify = '{verdict} {url} {oops}'", "not a valid template"),
    ("[review]\nverdict_pass = ''", "verdict_pass must be one nonempty line"),
    ("[review]\nverdict_changes = 'Verdict: pass'", "must differ"),
    *((f"[launch]\n{text}", error) for text, error in [
        ('preflight = "python check.py"', "argv list"),
        ('preflight = []', "argv list"),
        ('preflight = [""]', "argv list"),
        ('preflight = ["python", 1]', "argv list"),
        ('preflight = ["python", "\\u0000"]', "argv list"),
        ('preflight_timeout = 0', "positive finite"),
        ('preflight_timeout = -1', "positive finite"),
        ('preflight_timeout = true', "positive finite"),
        ('preflight_timeout = "300"', "positive finite"),
        ('preflight_timeout = inf', "positive finite"),
        ('preflight_timeout = nan', "positive finite"),
        ('keep_days = -1', "nonnegative finite"),
        ('keep_days = true', "nonnegative finite"),
        ('keep_days = "14"', "nonnegative finite"),
        ('keep_days = inf', "nonnegative finite"),
        ('require = "progress"', "require must be a list"),
        ('require = ["expect-hours"]', "require must be a list"),
        ('require = ["progress", 1]', "require must be a list"),
        ('prefligth = ["python"]', "unknown keys"),
    ]),
    *((f"[watch]\nidle_minutes = {value}", r"\[watch\] idle_minutes must be a nonnegative finite number")
      for value in ['-1', '"45"', 'true', 'nan', 'inf']),
    *((f"[watch]\n{key} = {value}", key) for key, value in [
        ("design_answer_minutes", "-1"), ("design_answer_minutes", "true"), ("design_answer_minutes", "inf"),
        ("unrouted_wait_minutes", "-1"), ("unrouted_wait_minutes", "nan"), ("unrouted_wait_minutes", "true"),
        ("executor_listener_minutes", "-1"), ("executor_listener_minutes", "true"),
        ("stale_minutes", "-1"), ("stale_minutes", "true"), ("overrun_factor", "-1"), ("overrun_factor", "nan"),
        ("overrun_factor", "0.5"),
    ]),
    *((text, "aliases") for text in ['[roles]\naliases = "wrong"', '[roles.aliases]\nDesigner = []',
                                     '[roles.aliases]\nDesigner = [1]', '[roles.aliases]\nDesigner = [""]',
                                     '[roles.aliases]\n"" = ["D"]']),
    ('code = "org/code"\n', "code needs repo too"),
    ('repo = "me/kitchen"\nshared = true\n', "needs a kitchen repo of its own"),
    ('repo = "o/r"\ncode = "o/r"\nshared = true\n', "needs a kitchen repo of its own"),
    ('repo = "me/kitchen"\ncode = "org/code"\nshared = "yes"\n', "shared must be true or false"),
    ('repo = "me/kitchen"\ncode = "not a repo"\n', "code must look like owner/name"),
]


@pytest.mark.parametrize("text, error", BAD_CONFIGS)
def test_bad_config_is_refused_with_its_key(tmp_path, text, error):
    with pytest.raises(ValueError, match=error):
        settings(tmp_path, text)


def test_session_name_template_defaults_and_fills_names_verbatim(tmp_path):
    assert settings(tmp_path).sessions.session_name(issue=57, name="Fix {x} 100%", repo="o/r") == \
        "【#57】Fix {x} 100%"
    loaded = settings(tmp_path, '[sessions]\nname = "{repo}#{issue:04d} {name}"')
    assert loaded.sessions.session_name(issue=7, name="Plot", repo="o/r") == "o/r#0007 Plot"


def test_board_status_falls_back_to_the_config_fields(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / config.FILE).write_text(CHINESE, encoding="utf-8")
    monkeypatch.delenv("DING_STATUS_FIELDS", raising=False)
    monkeypatch.setattr(ding, "unwrapped_tasks", lambda **kwargs: [])
    seen = {}
    monkeypatch.setattr(ding, "show_board", lambda path, all_threads, status, no_issue_lookup: seen.setdefault("fields", status))
    assert ding.main(["board", "--status"]) == 0
    assert seen["fields"] == ("状态", "在等", "关键数字", "下一步")
    monkeypatch.setenv("DING_STATUS_FIELDS", "A,B")
    seen.clear()
    assert ding.main(["board", "--status"]) == 0
    assert seen["fields"] == ("A", "B")


def test_log_entry_is_signed_with_utc_time_and_pending_line(tmp_path):
    moment = datetime(2026, 10, 14, 17, 5, tzinfo=timezone(timedelta(hours=8)))
    english = settings(tmp_path)
    assert orchestrate.log_body(["Merged PR #1"], [], moment, english) == (
        "Orchestrator: 09:05 UTC\n- Merged PR #1\n- Waiting for the user: none")
    chinese = settings(tmp_path, CHINESE)
    assert orchestrate.log_body(["a", "b"], ["#234 复核", "#215 方向"], moment, chinese).endswith(
        "- b\n- 待用户决定：#234 复核; #215 方向")
    assert orchestrate.signed(" 总编排：已转告", chinese) == "总编排：已转告"
    assert orchestrate.signed("已转告", chinese) == "总编排：已转告"
    assert orchestrate.signed("Passed on.", english) == "Orchestrator: Passed on."


def fake_call(responses, calls):
    lock = threading.Lock()
    def call(settings, *args):
        if args == ("gh", "api", f"repos/{settings.repository()}"):
            return SimpleNamespace(returncode=0, stdout='{"default_branch":"main"}', stderr="")
        with lock:
            calls.append(args)
            if (args[:4] == ("gh", "api", "--paginate", "--slurp")
                    and "/status?" in args[-1]
                    and len(responses) >= 2
                    and ('"check_runs"' in responses[0][1] or '"statuses"' in responses[1][1])):
                returncode, stdout = responses.pop(1)
            else:
                returncode, stdout = responses.pop(0)
        return SimpleNamespace(returncode=returncode, stdout=stdout, stderr="boom" if returncode else "")
    return call


@pytest.mark.parametrize("sent, comments", [(0, 1), (3, 1), (1, 0)])
def test_relay_comments_only_after_queued_delivery(tmp_path, monkeypatch, capsys, sent, comments):
    loaded = settings(tmp_path, 'repo = "o/r"')
    sends, calls = [], []
    monkeypatch.setattr(orchestrate.ding, "main", lambda argv: sends.append(argv) or sent)
    monkeypatch.setattr(orchestrate, "call", fake_call([(0, "https://comment")], calls))
    args = SimpleNamespace(ticket=42, message="Go ahead with stage 2.", message_file=None, comment=None,
                           no_comment=False, to=None, socket=None)
    assert orchestrate.relay(args, loaded) == (1 if sent == 1 else 0)
    assert sends == [["send", "o/r#42", "--from", "Orchestrator", "--message",
                      "Orchestrator: New decision; it replaces earlier relays not yet carried out.\n"
                      "Go ahead with stage 2.", "--steer", "--supersede"]]
    assert len(calls) == comments
    if comments:
        assert calls[0][:5] == ("gh", "issue", "comment", "42", "--repo")
        assert calls[0][-1] == "Orchestrator: Go ahead with stage 2."
        err = capsys.readouterr().err
        assert ("queued in the inbox of o/r#42" in err and "Do not resend" in err) == (sent == 3)
    else:
        assert "No comment was left" in capsys.readouterr().err


@pytest.mark.parametrize("queue, interrupt, tail", [
    (True, False, []), (False, True, ["--steer", "--supersede", "--interrupt"]),
])
def test_relay_queue_keeps_plain_message_and_interrupt_passes_through(tmp_path, monkeypatch, queue, interrupt, tail):
    loaded = settings(tmp_path, CHINESE + '\n[relay]\nsuperseding = "新决策，取代此前尚未执行的转达"\n')
    sends = []
    monkeypatch.setattr(orchestrate.ding, "main", lambda argv: sends.append(argv) or 0)
    args = SimpleNamespace(ticket=42, message="总编排：放行第 2 阶段。", message_file=None, comment=None,
                           no_comment=True, to=None, socket=None, queue=queue, interrupt=interrupt)
    assert orchestrate.relay(args, loaded) == 0
    text = "总编排：放行第 2 阶段。" if queue else "总编排：新决策，取代此前尚未执行的转达\n放行第 2 阶段。"
    assert sends == [["send", "o/r#42", "--from", "总编排", "--message", text, *tail]]




def view(state="OPEN", head="abc123", draft=False, body=""):
    return 0, json.dumps({"isDraft": draft, "state": state, "headRefOid": head, "mergeCommit": {"oid": "m1"},
                          "body": body, "baseRefName": "main"})


@pytest.mark.parametrize("responses, code, message", [
    ([view(), (0, ""), view("MERGED")], 0, "PR #7 merged as m1"),
    ([view(head="fff999")], 1, "review it again"),
    ([view(draft=True)], 1, "draft"),
    ([view("MERGED")], 1, "already merged"),
    ([view(), (0, ""), view()], 1, "find out why"),
])
def test_merge_only_at_the_reviewed_head(tmp_path, monkeypatch, capsys, responses, code, message):
    loaded = settings(tmp_path, 'repo = "o/r"')
    calls = []
    monkeypatch.setattr(orchestrate, "call", fake_call(responses, calls))
    assert orchestrate.merge(SimpleNamespace(pr=7, sha="abc"), loaded) == code
    captured = capsys.readouterr()
    assert message in captured.out + captured.err
    if len(calls) > 1:
        assert calls[1][-2:] == ("--match-head-commit", "abc123")




SESSION = "Codex session: 00000000-0000-4000-8000-000000000001"














def test_merge_required_checks_defaults_and_exact_names(tmp_path):
    assert settings(tmp_path).merge.required_checks == ()
    assert settings(tmp_path, "[merge]\nrequired_checks = []").merge.required_checks == ()
    assert settings(tmp_path, '[merge]\nrequired_checks = [" CI / test "]').merge.required_checks == (" CI / test ",)


def check_run(state="success", sha="abc123", name="ci"):
    return {"name": name, "head_sha": sha, "status": "in_progress" if state == "pending" else "completed",
            "conclusion": None if state == "pending" else state, "html_url": "https://checks/1"}


def commit_status(state="success", name="ci"):
    return {"context": name, "state": state, "target_url": "https://statuses/1"}


def check_responses(runs=(), statuses=(), sha="abc123"):
    return [(0, json.dumps([{"check_runs": list(runs)}])),
            (0, json.dumps([{"sha": sha, "statuses": list(statuses)}]))]


@pytest.mark.parametrize("source, state", [
    (source, state) for source, states in (
        ("run", ("success", "failure", "pending", "cancelled", "timed_out", "action_required",
                 "neutral", "skipped", "stale", "startup_failure", None)),
        ("status", ("success", "failure", "pending", "error"))) for state in states
])
def test_merge_requires_success_on_reviewed_head(tmp_path, monkeypatch, capsys, source, state):
    loaded = settings(tmp_path, 'repo = "o/r"\n[merge]\nrequired_checks = ["ci"]')
    calls = []
    responses = [view()] + check_responses(
        runs=[check_run(state)] if source == "run" else [],
        statuses=[commit_status(state)] if source == "status" else [])
    if state == "success":
        responses += [(0, ""), view("MERGED")]
    monkeypatch.setattr(orchestrate, "call", fake_call(responses, calls))
    assert orchestrate.merge(SimpleNamespace(pr=7, sha="abc"), loaded) == (0 if state == "success" else 1)
    assert set(calls[1:3]) == {
        ("gh", "api", "--paginate", "--slurp", "repos/o/r/commits/abc123/check-runs?filter=latest&per_page=100"),
        ("gh", "api", "--paginate", "--slurp", "repos/o/r/commits/abc123/status?per_page=100"),
    }
    if state == "success":
        assert calls[3][-2:] == ("--match-head-commit", "abc123")
    else:
        error = capsys.readouterr().err
        assert "ci" in error and "abc123" in error
        assert (state or "pending") in error
        if state == "pending" or state is None:
            assert "has not finished" in error
        if source == "run":
            assert "https://checks/1" in error
        else:
            assert "https://statuses/1" in error
        assert len(calls) == 3
    assert not responses


@pytest.mark.parametrize("runs, statuses, sha", [
    ([], [], "abc123"),
    ([check_run(sha="fff999")], [], "abc123"),
    ([], [commit_status()], "fff999"),
    ([check_run(name="other")], [commit_status(name="other")], "abc123"),
])
def test_merge_missing_or_other_commit_checks_do_not_count(tmp_path, monkeypatch, capsys, runs, statuses, sha):
    loaded = settings(tmp_path, 'repo = "o/r"\n[merge]\nrequired_checks = ["ci"]')
    calls = []
    monkeypatch.setattr(orchestrate, "call", fake_call([view()] + check_responses(runs, statuses, sha), calls))
    assert orchestrate.merge(SimpleNamespace(pr=7, sha="abc"), loaded) == 1
    assert "check ci has not finished on abc123 (missing)" in capsys.readouterr().err
    assert len(calls) == 3


def test_merge_checks_all_pages_and_both_sources(tmp_path, monkeypatch):
    loaded = settings(tmp_path, 'repo = "o/r"\n[merge]\nrequired_checks = ["ci", "deploy"]')
    responses = [view(), (0, json.dumps([{"check_runs": []}, {"check_runs": [check_run()]}])),
                 (0, json.dumps([{"sha": "abc123", "statuses": []},
                                 {"sha": "abc123", "statuses": [commit_status(name="deploy")]}])),
                 (0, ""), view("MERGED")]
    monkeypatch.setattr(orchestrate, "call", fake_call(responses, []))
    assert orchestrate.merge(SimpleNamespace(pr=7, sha="abc"), loaded) == 0
    assert not responses


def test_merge_reports_every_failed_required_check_and_duplicate(tmp_path, monkeypatch, capsys):
    loaded = settings(tmp_path, 'repo = "o/r"\n[merge]\nrequired_checks = ["ci", "deploy"]')
    calls = []
    responses = [view()] + check_responses([check_run(), check_run("failure")], [commit_status("error", "deploy")])
    monkeypatch.setattr(orchestrate, "call", fake_call(responses, calls))
    assert orchestrate.merge(SimpleNamespace(pr=7, sha="abc"), loaded) == 1
    error = capsys.readouterr().err
    assert "ci is failure" in error and "deploy is error" in error
    assert "https://checks/1" in error and "https://statuses/1" in error
    assert len(calls) == 3


@pytest.mark.parametrize("responses", [
    [(1, ""), (0, '[{"sha":"abc123","statuses":[]}]')],
    [(0, "not json"), (0, '[{"sha":"abc123","statuses":[]}]')],
    [(0, "[{}]"), (0, '[{"sha":"abc123","statuses":[]}]')],
    [(0, '{"check_runs": []}'), (0, '[{"sha":"abc123","statuses":[]}]')],
    [(0, '[{"check_runs": []}]'), (1, "")],
])
def test_merge_refuses_unreadable_check_data(tmp_path, monkeypatch, capsys, responses):
    loaded = settings(tmp_path, 'repo = "o/r"\n[merge]\nrequired_checks = ["ci"]')
    calls = []
    monkeypatch.setattr(orchestrate, "call", fake_call([view()] + responses, calls))
    assert orchestrate.merge(SimpleNamespace(pr=7, sha="abc"), loaded) == 1
    assert "cannot read" in capsys.readouterr().err
    assert not any(call[:3] == ("gh", "pr", "merge") for call in calls)


@pytest.mark.parametrize("pr", [view(draft=True), view(head="fff999")])
def test_merge_existing_gates_run_before_required_checks(tmp_path, monkeypatch, pr):
    loaded = settings(tmp_path, 'repo = "o/r"\n[merge]\nrequired_checks = ["ci"]')
    calls = []
    monkeypatch.setattr(orchestrate, "call", fake_call([pr], calls))
    assert orchestrate.merge(SimpleNamespace(pr=7, sha="abc"), loaded) == 1
    assert not any("/commits/" in argument for call in calls for argument in call)


def test_merge_empty_required_checks_keeps_existing_behavior(tmp_path, monkeypatch):
    loaded = settings(tmp_path, 'repo = "o/r"\n[merge]\nrequired_checks = []')
    calls = []
    monkeypatch.setattr(orchestrate, "call", fake_call([view(), (0, ""), view("MERGED")], calls))
    assert orchestrate.merge(SimpleNamespace(pr=7, sha="abc"), loaded) == 0
    assert len(calls) == 3 and calls[1][:3] == ("gh", "pr", "merge")


REFRESH = 'repo = "o/r"\n[merge]\nrequired_checks = ["ci"]\nrefresh = "refresh-checks {pr} --head {sha} --base {tip} \'a b\'"'


def tip(sha):
    return 0, json.dumps({"ref": "refs/heads/main", "object": {"sha": sha, "type": "commit"}})


def refresh_calls(calls):
    return [call for call in calls if call[0] == "refresh-checks"]


def test_merge_refresh_failure_refuses_before_merging(tmp_path, monkeypatch, capsys):
    loaded = settings(tmp_path, REFRESH)
    calls = []
    output = "\n".join(f"line {n}" for n in range(30))
    responses = [view(), *check_responses([check_run()]), tip("t1"), (1, output)]
    monkeypatch.setattr(orchestrate, "call", fake_call(responses, calls))
    assert orchestrate.merge(SimpleNamespace(pr=7, sha="abc"), loaded) == 1
    captured = capsys.readouterr()
    error = captured.err
    assert "refresh exited 1 against main t1" in error and "merge refused" in error
    assert "ding: refresh against main t1" in error and "refresh passed" not in error and captured.out == ""
    assert "line 29" in error and "boom" in error and "line 9\n" not in error
    assert calls[3] == ("gh", "api", "repos/o/r/git/ref/heads/main")
    assert not any(call[:3] == ("gh", "pr", "merge") for call in calls)
    assert not responses


def test_merge_refresh_success_substitutes_pr_and_sha_and_rereads_checks(tmp_path, monkeypatch, capsys):
    loaded = settings(tmp_path, REFRESH)
    calls = []
    responses = [view(), *check_responses([check_run()]), tip("t1"), (0, "fresh"),
                 *check_responses([check_run()]), tip("t1"), (0, ""), view("MERGED")]
    monkeypatch.setattr(orchestrate, "call", fake_call(responses, calls))
    assert orchestrate.merge(SimpleNamespace(pr=7, sha="abc"), loaded) == 0
    assert refresh_calls(calls) == [("refresh-checks", "7", "--head", "abc123", "--base", "t1", "a b")]
    assert any(c[-1].endswith("commits/abc123/check-runs?filter=latest&per_page=100") for c in calls[5:7])
    assert calls[-2][:3] == ("gh", "pr", "merge") and calls[-2][-2:] == ("--match-head-commit", "abc123")
    captured = capsys.readouterr()
    assert "ding: refresh against main t1: refresh-checks 7 --head abc123 --base t1 'a b'" in captured.err
    assert "ding: refresh passed: fresh" in captured.err
    assert captured.out == "PR #7 merged as m1\n"
    assert not responses


def test_merge_refresh_runs_without_required_checks(tmp_path, monkeypatch):
    loaded = settings(tmp_path, 'repo = "o/r"\n[merge]\nrefresh = "refresh-checks {pr}"')
    calls = []
    responses = [view(), tip("t1"), (0, ""), tip("t1"), (0, ""), view("MERGED")]
    monkeypatch.setattr(orchestrate, "call", fake_call(responses, calls))
    assert orchestrate.merge(SimpleNamespace(pr=7, sha="abc"), loaded) == 0
    assert refresh_calls(calls) == [("refresh-checks", "7")]
    assert not responses


def test_merge_refresh_that_fails_a_required_check_refuses(tmp_path, monkeypatch, capsys):
    loaded = settings(tmp_path, REFRESH)
    calls = []
    responses = [view(), *check_responses([check_run()]), tip("t1"), (0, ""),
                 *check_responses([], [commit_status("failure")])]
    monkeypatch.setattr(orchestrate, "call", fake_call(responses, calls))
    assert orchestrate.merge(SimpleNamespace(pr=7, sha="abc"), loaded) == 1
    assert "readiness blocks merge after refresh" in capsys.readouterr().err
    assert not any(call[:3] == ("gh", "pr", "merge") for call in calls)
    assert not responses


def test_merge_refresh_runs_again_when_the_tip_moves(tmp_path, monkeypatch):
    loaded = settings(tmp_path, REFRESH)
    calls = []
    responses = [view(), *check_responses([check_run()]), tip("t1"),
                 (0, ""), *check_responses([check_run()]), tip("t2"),
                 (0, ""), *check_responses([check_run()]), tip("t2"), (0, ""), view("MERGED")]
    monkeypatch.setattr(orchestrate, "call", fake_call(responses, calls))
    assert orchestrate.merge(SimpleNamespace(pr=7, sha="abc"), loaded) == 0
    assert [call[5] for call in refresh_calls(calls)] == ["t1", "t2"]
    assert not responses


def test_merge_refresh_refuses_when_the_tip_keeps_moving(tmp_path, monkeypatch, capsys):
    loaded = settings(tmp_path, REFRESH)
    calls = []
    responses = [view(), *check_responses([check_run()]), tip("t0")]
    for n in range(1, 4):
        responses += [(0, ""), *check_responses([check_run()]), tip(f"t{n}")]
    monkeypatch.setattr(orchestrate, "call", fake_call(responses, calls))
    assert orchestrate.merge(SimpleNamespace(pr=7, sha="abc"), loaded) == 1
    assert "main kept moving" in capsys.readouterr().err
    assert [call[5] for call in refresh_calls(calls)] == ["t0", "t1", "t2"]
    assert not any(call[:3] == ("gh", "pr", "merge") for call in calls)
    assert not responses


def test_merge_refresh_that_cannot_start_refuses(tmp_path, monkeypatch, capsys):
    loaded = settings(tmp_path, REFRESH)
    calls = []
    inner = fake_call([view(), *check_responses([check_run()]), tip("t1")], calls)

    def call(settings, *args):
        if args[0] == "refresh-checks":
            raise FileNotFoundError(2, "No such file or directory", "refresh-checks")
        return inner(settings, *args)
    monkeypatch.setattr(orchestrate, "call", call)
    assert orchestrate.merge(SimpleNamespace(pr=7, sha="abc"), loaded) == 1
    assert "refresh could not run (refresh-checks 7 --head abc123 --base t1 'a b')" in capsys.readouterr().err


def test_merge_refresh_does_not_run_when_readiness_already_blocks(tmp_path, monkeypatch):
    loaded = settings(tmp_path, REFRESH)
    calls = []
    monkeypatch.setattr(orchestrate, "call", fake_call([view(), *check_responses([check_run("failure")])], calls))
    assert orchestrate.merge(SimpleNamespace(pr=7, sha="abc"), loaded) == 1
    assert not refresh_calls(calls) and len(calls) == 3


def test_merge_refresh_defaults_to_off(tmp_path):
    assert settings(tmp_path).merge.refresh == ""
    assert settings(tmp_path, '[merge]\nrefresh = ""').merge.refresh == ""


@pytest.mark.parametrize("argv, phrases", [
    ([], ("List sessions", "latest final reply", "status as JSON", "Send a message", "message a session when it exits",
          "new tmux session", "review")),
    (["merge"], ("required_checks", "review_check", "no bypass", "refresh")),
    (["night"], ("open", "show", "close", "[log] issue", "calls no model")),
    (["watch"], ("--for NAME", "executor comments waiting on", "review:<NAME>", "stale/idle", "[roles.aliases]",
                 "[status] paused", "design_answer_minutes", "awaiting-user", "status labels older")),
    (["waits"], ("--for", "--minutes", "--json", "Read-only", "design_answer_minutes")),
    (["review"], ("--body-file", "review_check")),
    (["rule"], ("--reply-to", "--notify", "--no-notify", "notify_types", "--edit-body", "--base", "--force",
                "check-refs", "SendMessage")),
])
def test_help_names_what_agents_look_up(capsys, argv, phrases):
    """Skills send agents to `ding ... --help`, so these phrases are what an agent reads there."""
    with pytest.raises(SystemExit) as exc:
        ding.main([*argv, "--help"])
    assert exc.value.code == 0
    text = " ".join(capsys.readouterr().out.split())
    assert [phrase for phrase in phrases if phrase not in text] == []


@pytest.mark.parametrize("argv, error", [
    (["merge", "7", "abc", "--ticket", "3"], "unrecognized arguments: --ticket"),
    (["merge", "7", "abc", "--no-ticket"], "unrecognized arguments: --no-ticket"),
])
def test_merge_has_no_ticket_gate_options(capsys, argv, error):
    with pytest.raises(SystemExit) as exc:
        ding.main(argv)
    assert exc.value.code == 2
    assert error in capsys.readouterr().err


def test_merge_command_reaches_the_gate(tmp_path, monkeypatch):
    loaded = settings(tmp_path, 'repo = "o/r"')
    monkeypatch.setattr(config, "load", lambda: loaded)
    calls = []
    monkeypatch.setattr(orchestrate, "call", fake_call([view(), (0, ""), view("MERGED")], calls))
    assert ding.main(["merge", "7", "abc"]) == 0
    assert calls[1][:3] == ("gh", "pr", "merge")


def test_merge_refuses_hold_merge_label_on_pr_or_linked_ticket(tmp_path, monkeypatch, capsys):
    loaded = settings(tmp_path, 'repo = "o/r"')
    monkeypatch.setattr(config, "load", lambda: loaded)
    pr_held = json.loads(view()[1]) | {"labels": [{"name": "hold-merge"}]}
    calls = []
    monkeypatch.setattr(orchestrate, "call", fake_call([(0, json.dumps(pr_held))], calls))
    assert ding.main(["merge", "7", "abc"]) == 1
    assert "hold label 'hold-merge'" in capsys.readouterr().err

    pr_linked = json.loads(view(body="Closes #42")[1]) | {"labels": []}
    calls = []
    gh_router(monkeypatch, [
        (("api", "repos/o/r", "issues/42"), json.dumps({"labels": [{"name": "hold-merge"}]})),
        (("api", "repos/o/r"), json.dumps({"default_branch": "main"})),
        (("pr", "view", "7"), json.dumps(pr_linked)),
    ], calls)
    assert ding.main(["merge", "7", "abc"]) == 1
    assert "linked ticket #42 carries hold label 'hold-merge'" in capsys.readouterr().err


def test_merge_refuses_post_review_actionable_ruling_unless_ack_ruling_and_ignores_record(tmp_path, monkeypatch, capsys):
    loaded = settings(tmp_path, CHINESE + '\n[merge]\nreview_check = "review"\n'
                                '[rule]\nsignatures = ["总工程师："]\ntype_label = "类型"\n'
                                'types = ["可执行", "建议，待用户决定", "记录"]\n')
    monkeypatch.setattr(config, "load", lambda: loaded)
    reviewed_at = "2026-12-07T21:31:31Z"
    pr_open = json.loads(view(head="abc123", body="Fixes #42")[1]) | {"labels": []}
    pr_merged = json.loads(view(state="MERGED", head="abc123", body="Fixes #42")[1]) | {"labels": []}
    status_payload = json.dumps([{"sha": "abc123", "statuses": [
        {"context": "review", "state": "success", "target_url": "https://r", "updated_at": reviewed_at}]}])

    def run_merge(comments, extra_argv=()):
        calls = []
        pr_views = [json.dumps(pr_open), json.dumps(pr_merged)]

        def fake_gh(cfg, *args):
            calls.append(args)
            joined = " ".join(args)
            if args[:3] == ("gh", "pr", "view"):
                return SimpleNamespace(returncode=0, stdout=pr_views.pop(0), stderr="")
            if args == ("gh", "api", "repos/o/r"):
                return SimpleNamespace(returncode=0, stdout='{"default_branch":"main"}', stderr="")
            if "check-runs" in joined:
                return SimpleNamespace(returncode=0, stdout='[{"check_runs":[]}]', stderr="")
            if "commits/abc123/status" in joined:
                return SimpleNamespace(returncode=0, stdout=status_payload, stderr="")
            if "issues/42/comments" in joined:
                return SimpleNamespace(returncode=0, stdout=json.dumps([comments]), stderr="")
            if "issues/42" in joined:
                return SimpleNamespace(returncode=0, stdout='{"labels":[]}', stderr="")
            if args[:3] == ("gh", "pr", "merge"):
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            pytest.fail(f"unexpected call: {args}")

        monkeypatch.setattr(orchestrate, "call", fake_gh)
        monkeypatch.setattr(rule, "call", fake_gh)
        return ding.main(["merge", "7", "abc", *extra_argv]), calls

    actionable_post = {"created_at": "2026-12-07T21:32:00Z", "html_url": "https://r/c1",
                       "body": "总工程师：合入前要改\n类型：可执行\n请补测试"}
    record_post = {"created_at": "2026-12-07T21:32:00Z", "html_url": "https://r/c2",
                   "body": "总工程师：备注\n类型：记录\n仅供参考"}
    actionable_pre = {"created_at": "2026-12-07T21:00:00Z", "html_url": "https://r/c0",
                      "body": "总工程师：早先裁定\n类型：可执行\n已处理"}

    code, calls = run_merge([actionable_post])
    assert code == 1 and "post-review actionable ruling" in capsys.readouterr().err
    assert not any(c[:3] == ("gh", "pr", "merge") for c in calls)

    code, calls = run_merge([actionable_post], ("--ack-ruling",))
    assert code == 0 and any(c[:3] == ("gh", "pr", "merge") for c in calls)

    code, calls = run_merge([record_post, actionable_pre])
    assert code == 0 and any(c[:3] == ("gh", "pr", "merge") for c in calls)


def test_review_and_merge_support_cross_repo_override(tmp_path, monkeypatch, capsys):
    loaded = settings(tmp_path, 'repo = "o/kitchen"\n[merge]\nreview_check = "review"\n'
                                'required_checks = ["hca-check"]\nrefresh = "false {pr}"\n')
    monkeypatch.setattr(config, "load", lambda: loaded)
    body = tmp_path / "review.md"
    body.write_text("Looks good.", encoding="utf-8")
    calls = []
    sha = "abcdef0123456789"
    monkeypatch.setattr(orchestrate, "call", fake_call([
        (0, json.dumps({"headRefOid": sha})),
        (0, '{"html_url":"https://github.com/o/other/pull/20#issuecomment-1"}'),
        (0, "{}"),
    ], calls))
    assert ding.main(["review", "20", sha[:8], "pass", "--repo", "o/other", "--ticket", "42",
                      "--body-file", str(body)]) == 0
    assert calls[0][:6] == ("gh", "pr", "view", "20", "--repo", "o/other")
    assert calls[1][2] == "repos/o/other/issues/20/comments"
    assert calls[2][2] == f"repos/o/other/statuses/{sha}"

    pr_open = json.loads(view(head=sha)[1]) | {"labels": []}
    pr_merged = json.loads(view(state="MERGED", head=sha)[1]) | {"labels": []}
    pr_views = [json.dumps(pr_open), json.dumps(pr_merged)]
    merge_calls = []

    def fake_merge_call(cfg, *args):
        merge_calls.append(args)
        joined = " ".join(args)
        if args[:3] == ("gh", "pr", "view"):
            return SimpleNamespace(returncode=0, stdout=pr_views.pop(0), stderr="")
        if args == ("gh", "api", "repos/o/other"):
            return SimpleNamespace(returncode=0, stdout='{"default_branch":"main"}', stderr="")
        if "check-runs" in joined:
            return SimpleNamespace(returncode=0, stdout='[{"check_runs":[]}]', stderr="")
        if f"commits/{sha}/status" in joined:
            return SimpleNamespace(returncode=0, stdout=json.dumps([{"sha": sha, "statuses": [
                {"context": "review", "state": "success", "target_url": "https://r"}]}]), stderr="")
        if args[:3] == ("gh", "pr", "merge"):
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        pytest.fail(f"unexpected call: {args}")

    monkeypatch.setattr(orchestrate, "call", fake_merge_call)
    assert ding.main(["merge", "20", sha[:8], "--repo", "o/other"]) == 0
    err = capsys.readouterr().err
    assert "skipping [merge] refresh for cross-repo o/other" in err
    assert any(c[:6] == ("gh", "pr", "merge", "20", "--repo", "o/other") for c in merge_calls)

    assert ding.main(["merge", "20", sha[:8], "--repo", "invalid-repo"]) == 1
    assert "--repo must look like owner/name" in capsys.readouterr().err


def test_linked_tickets_only_matches_explicit_directives_and_ticket_lines():
    body = (
        "Summary: see #999, related to #888, follow-up to o/r#777, prefixes #666, references #555.\n"
        "Ticket #444 explains background; also https://github.com/o/r/issues/333 and Refs PR #222.\n"
        "Ticket: see #111 for context.\n"
        "Inline `Closes #101` should be ignored.\n"
        "```\n"
        "Fixes #102\n"
        "票：#103\n"
        "```\n"
        "Closes #10. Also mentions #998.\n"
        "Fixes o/other#20, #21 and https://github.com/a/b/issues/30\n"
        "Resolves: #40\n"
        "Refs #50\n"
        "票：#60\n"
        "母票：o/kitchen#70\n"
        "- Ticket: #80, o/other#20\n"
    )
    assert orchestrate.linked_tickets(body, "o/target") == [
        ("o/target", 10),
        ("o/other", 20),
        ("o/target", 21),
        ("a/b", 30),
        ("o/target", 40),
        ("o/target", 50),
        ("o/target", 60),
        ("o/kitchen", 70),
        ("o/target", 80),
    ]


def test_merge_ignores_prose_ticket_mentions_and_blocks_explicit_links_including_cross_repo(tmp_path, monkeypatch, capsys):
    loaded = settings(tmp_path, 'repo = "o/kitchen"')
    monkeypatch.setattr(config, "load", lambda: loaded)

    # Prose mention of #999 must NOT trigger issue lookup or block merge.
    pr_prose = json.loads(view(body="See #999 for background; related to o/kitchen#998.")[1]) | {"labels": []}
    pr_merged = json.loads(view(state="MERGED", body=pr_prose["body"])[1]) | {"labels": []}
    pr_views = [json.dumps(pr_prose), json.dumps(pr_merged)]
    prose_calls = []

    def fake_prose(cfg, *args):
        prose_calls.append(args)
        if args[:3] == ("gh", "pr", "view"):
            return SimpleNamespace(returncode=0, stdout=pr_views.pop(0), stderr="")
        if args == ("gh", "api", "repos/o/kitchen"):
            return SimpleNamespace(returncode=0, stdout='{"default_branch":"main"}', stderr="")
        if args[:3] == ("gh", "pr", "merge"):
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        pytest.fail(f"unexpected call (prose #999 should not be fetched): {args}")

    monkeypatch.setattr(orchestrate, "call", fake_prose)
    assert ding.main(["merge", "7", "abc"]) == 0
    assert any(c[:3] == ("gh", "pr", "merge") for c in prose_calls)
    capsys.readouterr()

    # Explicit directives and structured ticket lines DO block when the ticket has hold-merge.
    for body_text in ("Closes #999", "Refs #999", "票：#999", "Ticket: #999", "母票：#999"):
        pr_linked = json.loads(view(body=body_text)[1]) | {"labels": []}
        calls = []
        gh_router(monkeypatch, [
            (("api", "repos/o/kitchen/issues/999"), json.dumps({"labels": [{"name": "hold-merge"}]})),
            (("api", "repos/o/kitchen"), json.dumps({"default_branch": "main"})),
            (("pr", "view", "7"), json.dumps(pr_linked)),
        ], calls)
        assert ding.main(["merge", "7", "abc"]) == 1, f"expected block for {body_text!r}"
        assert "linked ticket #999 carries hold label 'hold-merge'" in capsys.readouterr().err
        assert not any(c[:3] == ("gh", "pr", "merge") for c in calls)

    # Cross-repo --repo binds bare #132 to o/other (not o/kitchen), respects explicit o/kitchen#42, and ignores prose #999.
    pr_cross = json.loads(view(body="Fixes #132.\nRefs o/kitchen#42.\nSee #999 for background.")[1]) | {"labels": []}
    cross_calls = []

    def fake_cross_hold_other(cfg, *args):
        cross_calls.append(args)
        if args[:3] == ("gh", "pr", "view"):
            return SimpleNamespace(returncode=0, stdout=json.dumps(pr_cross), stderr="")
        if args == ("gh", "api", "repos/o/other"):
            return SimpleNamespace(returncode=0, stdout='{"default_branch":"main"}', stderr="")
        if args == ("gh", "api", "repos/o/other/issues/132"):
            return SimpleNamespace(returncode=0, stdout=json.dumps({"labels": [{"name": "hold-merge"}]}), stderr="")
        if args == ("gh", "api", "repos/o/kitchen/issues/42"):
            return SimpleNamespace(returncode=0, stdout='{"labels":[]}', stderr="")
        pytest.fail(f"unexpected call: {args}")

    monkeypatch.setattr(orchestrate, "call", fake_cross_hold_other)
    assert ding.main(["merge", "20", "abc", "--repo", "o/other"]) == 1
    assert "linked ticket o/other#132 carries hold label 'hold-merge'" in capsys.readouterr().err
    assert ("gh", "api", "repos/o/other/issues/132") in cross_calls
    assert not any("repos/o/kitchen/issues/132" in " ".join(c) for c in cross_calls)

    # When o/other#132 is clean, explicit o/kitchen#42 is still checked in o/kitchen and prose #999 is ignored.
    cross_calls2 = []

    def fake_cross_hold_kitchen(cfg, *args):
        cross_calls2.append(args)
        if args[:3] == ("gh", "pr", "view"):
            return SimpleNamespace(returncode=0, stdout=json.dumps(pr_cross), stderr="")
        if args == ("gh", "api", "repos/o/other"):
            return SimpleNamespace(returncode=0, stdout='{"default_branch":"main"}', stderr="")
        if args == ("gh", "api", "repos/o/other/issues/132"):
            return SimpleNamespace(returncode=0, stdout='{"labels":[]}', stderr="")
        if args == ("gh", "api", "repos/o/kitchen/issues/42"):
            return SimpleNamespace(returncode=0, stdout=json.dumps({"labels": [{"name": "hold-merge"}]}), stderr="")
        pytest.fail(f"unexpected call: {args}")

    monkeypatch.setattr(orchestrate, "call", fake_cross_hold_kitchen)
    assert ding.main(["merge", "20", "abc", "--repo", "o/other"]) == 1
    assert "linked ticket o/kitchen#42 carries hold label 'hold-merge'" in capsys.readouterr().err
    assert not any("issues/999" in " ".join(c) for c in cross_calls2)


def test_merge_refuses_cleanly_when_linked_ticket_lookup_fails(tmp_path, monkeypatch, capsys):
    loaded = settings(tmp_path, 'repo = "o/r"\n[merge]\nreview_check = "review"\n')
    monkeypatch.setattr(config, "load", lambda: loaded)
    reviewed_at = "2026-12-07T21:31:31Z"
    pr_open = json.loads(view(head="abc123", body="Closes #42")[1]) | {"labels": []}
    status_payload = json.dumps([{"sha": "abc123", "statuses": [
        {"context": "review", "state": "success", "target_url": "https://r", "updated_at": reviewed_at}]}])

    # 1. Issue lookup fails (HTTP 500) -> _check_hold_and_rulings returns refusal without raising, ding merge exits 1.
    calls = []

    def fake_issue_err(cfg, *args):
        calls.append(args)
        joined = " ".join(args)
        if args[:3] == ("gh", "pr", "view"):
            return SimpleNamespace(returncode=0, stdout=json.dumps(pr_open), stderr="")
        if args == ("gh", "api", "repos/o/r"):
            return SimpleNamespace(returncode=0, stdout='{"default_branch":"main"}', stderr="")
        if "check-runs" in joined:
            return SimpleNamespace(returncode=0, stdout='[{"check_runs":[]}]', stderr="")
        if "commits/abc123/status" in joined:
            return SimpleNamespace(returncode=0, stdout=status_payload, stderr="")
        if "issues/42" in joined:
            return SimpleNamespace(returncode=1, stdout="", stderr="gh: Internal Server Error (HTTP 500)")
        pytest.fail(f"unexpected call: {args}")

    monkeypatch.setattr(orchestrate, "call", fake_issue_err)
    direct = orchestrate._check_hold_and_rulings(loaded, "o/r", pr_open, reviewed_at)
    assert direct is not None and "cannot read linked ticket #42" in direct and "HTTP 500" in direct

    assert ding.main(["merge", "7", "abc"]) == 1
    err = capsys.readouterr().err
    assert "cannot read linked ticket #42" in err and "HTTP 500" in err and "merge refused" in err
    assert "cannot read PR #7" not in err
    assert not any(c[:3] == ("gh", "pr", "merge") for c in calls)

    # 2. Malformed JSON on issue lookup -> refuses cleanly without traceback.
    monkeypatch.setattr(orchestrate, "call", lambda cfg, *args: (
        SimpleNamespace(returncode=0, stdout="not-json", stderr="") if "issues/42" in " ".join(args)
        else fake_issue_err(cfg, *args)
    ))
    assert ding.main(["merge", "7", "abc"]) == 1
    err = capsys.readouterr().err
    assert "cannot read linked ticket #42" in err and "merge refused" in err

    # 3. Issue lookup succeeds, comments lookup fails -> refuses cleanly without traceback.
    calls2 = []

    def fake_comments_err(cfg, *args):
        calls2.append(args)
        joined = " ".join(args)
        if args[:3] == ("gh", "pr", "view"):
            return SimpleNamespace(returncode=0, stdout=json.dumps(pr_open), stderr="")
        if args == ("gh", "api", "repos/o/r"):
            return SimpleNamespace(returncode=0, stdout='{"default_branch":"main"}', stderr="")
        if "check-runs" in joined:
            return SimpleNamespace(returncode=0, stdout='[{"check_runs":[]}]', stderr="")
        if "commits/abc123/status" in joined:
            return SimpleNamespace(returncode=0, stdout=status_payload, stderr="")
        if "issues/42/comments" in joined:
            return SimpleNamespace(returncode=1, stdout="", stderr="gh: API rate limit exceeded (HTTP 403)")
        if "issues/42" in joined:
            return SimpleNamespace(returncode=0, stdout='{"labels":[]}', stderr="")
        pytest.fail(f"unexpected call: {args}")

    monkeypatch.setattr(orchestrate, "call", fake_comments_err)
    monkeypatch.setattr(rule, "call", fake_comments_err)
    assert ding.main(["merge", "7", "abc"]) == 1
    err = capsys.readouterr().err
    assert "cannot read comments on linked ticket #42" in err and "HTTP 403" in err and "merge refused" in err
    assert not any(c[:3] == ("gh", "pr", "merge") for c in calls2)


def test_merge_notices_when_post_review_ruling_check_is_skipped(tmp_path, monkeypatch, capsys):
    pr_open = json.loads(view(head="abc123", body="Closes #42")[1]) | {"labels": []}
    pr_merged = json.loads(view(state="MERGED", head="abc123", body="Closes #42")[1]) | {"labels": []}
    loaded_no_rc = settings(tmp_path, 'repo = "o/r"\n')
    loaded_rc = settings(tmp_path, 'repo = "o/r"\n[merge]\nreview_check = "review"\n')

    # Case 1: [merge] review_check is not configured -> prints explicit skip notice on stderr.
    monkeypatch.setattr(config, "load", lambda: loaded_no_rc)
    views = [json.dumps(pr_open), json.dumps(pr_merged)]

    def fake_no_rc(cfg, *args):
        if args[:3] == ("gh", "pr", "view"):
            return SimpleNamespace(returncode=0, stdout=views.pop(0), stderr="")
        if args == ("gh", "api", "repos/o/r"):
            return SimpleNamespace(returncode=0, stdout='{"default_branch":"main"}', stderr="")
        if args == ("gh", "api", "repos/o/r/issues/42"):
            return SimpleNamespace(returncode=0, stdout='{"labels":[]}', stderr="")
        if args[:3] == ("gh", "pr", "merge"):
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        pytest.fail(f"unexpected call: {args}")

    monkeypatch.setattr(orchestrate, "call", fake_no_rc)
    assert ding.main(["merge", "7", "abc"]) == 0
    err = capsys.readouterr().err
    assert "post-review ruling check skipped" in err and "review_check" in err

    # Case 2: [merge] review_check is configured, but status has no updated_at/created_at -> prints explicit skip notice.
    monkeypatch.setattr(config, "load", lambda: loaded_rc)
    views2 = [json.dumps(pr_open), json.dumps(pr_merged)]

    def fake_no_ts(cfg, *args):
        joined = " ".join(args)
        if args[:3] == ("gh", "pr", "view"):
            return SimpleNamespace(returncode=0, stdout=views2.pop(0), stderr="")
        if args == ("gh", "api", "repos/o/r"):
            return SimpleNamespace(returncode=0, stdout='{"default_branch":"main"}', stderr="")
        if "check-runs" in joined:
            return SimpleNamespace(returncode=0, stdout='[{"check_runs":[]}]', stderr="")
        if "commits/abc123/status" in joined:
            return SimpleNamespace(returncode=0, stdout=json.dumps([{"sha": "abc123", "statuses": [
                {"context": "review", "state": "success", "target_url": "https://r"}]}]), stderr="")
        if args == ("gh", "api", "repos/o/r/issues/42"):
            return SimpleNamespace(returncode=0, stdout='{"labels":[]}', stderr="")
        if args[:3] == ("gh", "pr", "merge"):
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        pytest.fail(f"unexpected call: {args}")

    monkeypatch.setattr(orchestrate, "call", fake_no_ts)
    assert ding.main(["merge", "7", "abc"]) == 0
    err = capsys.readouterr().err
    assert "post-review ruling check skipped" in err and "updated_at" in err

    # Case 3: With --ack-ruling, skip notice is suppressed since the caller explicitly acknowledged rulings.
    views3 = [json.dumps(pr_open), json.dumps(pr_merged)]
    monkeypatch.setattr(orchestrate, "call", lambda cfg, *args: (
        SimpleNamespace(returncode=0, stdout=views3.pop(0), stderr="") if args[:3] == ("gh", "pr", "view")
        else fake_no_ts(cfg, *args)
    ))
    assert ding.main(["merge", "7", "abc", "--ack-ruling"]) == 0
    assert "post-review ruling check skipped" not in capsys.readouterr().err


def test_repo_override_case_insensitive_same_repo_keeps_gates(tmp_path, monkeypatch, capsys):
    shared_dir = tmp_path / "shared"
    shared_dir.mkdir()
    own_dir = tmp_path / "own"
    own_dir.mkdir()
    shared_cfg = settings(shared_dir, 'repo = "owner/kitchen"\ncode = "owner/code"\nshared = true\n'
                                      '[merge]\nreview_check = "review"\n')
    own_cfg = settings(own_dir, 'repo = "owner/repo"\n[merge]\nreview_check = "review"\n'
                                'required_checks = ["ci"]\nrefresh = "false {pr}"\n')

    # 1. Shared code repo: --repo with different casing matching config.code_repo() still refuses team merge and
    #    still requires --ticket on ding review.
    monkeypatch.setattr(config, "load", lambda: shared_cfg)
    monkeypatch.setattr(orchestrate, "call", lambda *args: pytest.fail(f"unexpected gh call: {args}"))
    assert ding.main(["merge", "7", "abc", "--repo", "Owner/Code"]) == 1
    assert "the team merges PRs in owner/code" in capsys.readouterr().err

    body_file = tmp_path / "review.md"
    body_file.write_text("Looks good.", encoding="utf-8")
    assert ding.main(["review", "7", "abc", "pass", "--repo", "Owner/Code", "--body-file", str(body_file)]) == 1
    assert "add --ticket N" in capsys.readouterr().err

    # 2. Non-shared repo: --repo with different casing matching config.code_repo() still enforces required_checks
    #    on merge and still refuses --ticket on review.
    monkeypatch.setattr(config, "load", lambda: own_cfg)
    assert ding.main(["review", "7", "abc", "pass", "--repo", "Owner/Repo", "--ticket", "42",
                      "--body-file", str(body_file)]) == 1
    assert "drop --ticket" in capsys.readouterr().err

    pr_open = json.loads(view(head="abc123")[1]) | {"labels": []}
    calls = []

    def fake_missing_ci(cfg, *args):
        calls.append(args)
        joined = " ".join(args)
        if args[:3] == ("gh", "pr", "view"):
            return SimpleNamespace(returncode=0, stdout=json.dumps(pr_open), stderr="")
        if args == ("gh", "api", "repos/owner/repo"):
            return SimpleNamespace(returncode=0, stdout='{"default_branch":"main"}', stderr="")
        if "check-runs" in joined:
            return SimpleNamespace(returncode=0, stdout='[{"check_runs":[]}]', stderr="")
        if "commits/abc123/status" in joined:
            return SimpleNamespace(returncode=0, stdout=json.dumps([{"sha": "abc123", "statuses": [
                {"context": "review", "state": "success", "target_url": "https://r"}]}]), stderr="")
        pytest.fail(f"unexpected call: {args}")

    monkeypatch.setattr(orchestrate, "call", fake_missing_ci)
    assert ding.main(["merge", "7", "abc", "--repo", "Owner/Repo"]) == 1
    err = capsys.readouterr().err
    assert "check ci has not finished on abc123 (missing)" in err
    assert not any(c[:3] == ("gh", "pr", "merge") for c in calls)

    # When ci and review both pass on mixed-case --repo Owner/Repo, [merge] refresh still runs (not skipped).
    def fake_ci_pass_then_refresh(cfg, *args):
        joined = " ".join(args)
        if args[:3] == ("gh", "pr", "view"):
            return SimpleNamespace(returncode=0, stdout=json.dumps(pr_open), stderr="")
        if args == ("gh", "api", "repos/owner/repo"):
            return SimpleNamespace(returncode=0, stdout='{"default_branch":"main"}', stderr="")
        if "check-runs" in joined:
            return SimpleNamespace(returncode=0, stdout=json.dumps([{"check_runs": [check_run()]}]), stderr="")
        if "commits/abc123/status" in joined:
            return SimpleNamespace(returncode=0, stdout=json.dumps([{"sha": "abc123", "statuses": [
                {"context": "review", "state": "success", "target_url": "https://r"}]}]), stderr="")
        if args == ("gh", "api", "repos/owner/repo/git/ref/heads/main"):
            return SimpleNamespace(returncode=0, stdout='{"object":{"sha":"t1"}}', stderr="")
        if args == ("false", "7"):
            return SimpleNamespace(returncode=1, stdout="", stderr="refresh ran")
        pytest.fail(f"unexpected call: {args}")

    monkeypatch.setattr(orchestrate, "call", fake_ci_pass_then_refresh)
    assert ding.main(["merge", "7", "abc", "--repo", "Owner/Repo"]) == 1
    err = capsys.readouterr().err
    assert "refresh exited 1" in err and "skipping [merge] refresh" not in err


def test_linked_tickets_binds_ticket_lines_to_kitchen_repo_in_split_kitchen():
    body = (
        "票：#42\n"
        "母票：#43, owner/other#7\n"
        "- Ticket: #44\n"
        "Issue: #45\n"
        "Ticket: #46; Closes #95\n"
        "Closes #99\n"
        "Fixes #42\n"
        "Refs Owner/Kitchen#42, #98\n"
    )
    assert orchestrate.linked_tickets(body, "owner/code", kitchen_repo="owner/kitchen") == [
        ("owner/kitchen", 42),
        ("owner/kitchen", 43),
        ("owner/other", 7),
        ("owner/kitchen", 44),
        ("owner/kitchen", 45),
        ("owner/kitchen", 46),
        ("owner/code", 95),
        ("owner/code", 99),
        ("owner/code", 42),
        ("owner/code", 98),
    ]


def test_merge_split_kitchen_binds_ticket_lines_to_kitchen_repo_and_directives_to_code_repo(
    tmp_path, monkeypatch, capsys,
):
    loaded = settings(tmp_path, 'repo = "owner/kitchen"\ncode = "owner/code"\n'
                                '[merge]\nreview_check = "review"\n'
                                '[rule]\nsignatures = ["Designer: "]\ntype_label = "Type"\n'
                                'types = ["actionable", "record"]\n')
    monkeypatch.setattr(config, "load", lambda: loaded)
    reviewed_at = "2026-12-07T21:31:31Z"
    status_payload = json.dumps([{"sha": "abc123", "statuses": [
        {"context": "review", "state": "success", "target_url": "https://r", "updated_at": reviewed_at}]}])
    pr_body = "票：#42\nCloses #99"
    pr_open = json.loads(view(head="abc123", body=pr_body)[1]) | {"labels": []}

    # 1. Hold label on owner/kitchen#42 blocks merge; owner/code#42 is never queried.
    calls1 = []

    def fake_kitchen_hold(cfg, *args):
        calls1.append(args)
        joined = " ".join(args)
        if args[:3] == ("gh", "pr", "view"):
            return SimpleNamespace(returncode=0, stdout=json.dumps(pr_open), stderr="")
        if args == ("gh", "api", "repos/owner/code"):
            return SimpleNamespace(returncode=0, stdout='{"default_branch":"main"}', stderr="")
        if "check-runs" in joined:
            return SimpleNamespace(returncode=0, stdout='[{"check_runs":[]}]', stderr="")
        if "commits/abc123/status" in joined:
            return SimpleNamespace(returncode=0, stdout=status_payload, stderr="")
        if args == ("gh", "api", "repos/owner/kitchen/issues/42"):
            return SimpleNamespace(returncode=0, stdout=json.dumps({"labels": [{"name": "hold-merge"}]}), stderr="")
        if args == ("gh", "api", "repos/owner/code/issues/99"):
            return SimpleNamespace(returncode=0, stdout='{"labels":[]}', stderr="")
        pytest.fail(f"unexpected call: {args}")

    monkeypatch.setattr(orchestrate, "call", fake_kitchen_hold)
    assert ding.main(["merge", "7", "abc"]) == 1
    assert "linked ticket owner/kitchen#42 carries hold label 'hold-merge'" in capsys.readouterr().err
    assert ("gh", "api", "repos/owner/kitchen/issues/42") in calls1
    assert not any("repos/owner/code/issues/42" in " ".join(c) for c in calls1)

    # 2. With mixed-case same-repo --repo Owner/Code: owner/kitchen#42 is clean, Closes #99 resolves to owner/code#99.
    calls2 = []

    def fake_code_hold(cfg, *args):
        calls2.append(args)
        joined = " ".join(args)
        if args[:3] == ("gh", "pr", "view"):
            return SimpleNamespace(returncode=0, stdout=json.dumps(pr_open), stderr="")
        if args == ("gh", "api", "repos/owner/code"):
            return SimpleNamespace(returncode=0, stdout='{"default_branch":"main"}', stderr="")
        if "check-runs" in joined:
            return SimpleNamespace(returncode=0, stdout='[{"check_runs":[]}]', stderr="")
        if "commits/abc123/status" in joined:
            return SimpleNamespace(returncode=0, stdout=status_payload, stderr="")
        if args == ("gh", "api", "repos/owner/kitchen/issues/42"):
            return SimpleNamespace(returncode=0, stdout='{"labels":[]}', stderr="")
        if args == ("gh", "api", "repos/owner/code/issues/99"):
            return SimpleNamespace(returncode=0, stdout=json.dumps({"labels": [{"name": "hold-merge"}]}), stderr="")
        pytest.fail(f"unexpected call: {args}")

    monkeypatch.setattr(orchestrate, "call", fake_code_hold)
    assert ding.main(["merge", "7", "abc", "--repo", "Owner/Code"]) == 1
    assert "linked ticket #99 carries hold label 'hold-merge'" in capsys.readouterr().err
    assert ("gh", "api", "repos/owner/kitchen/issues/42") in calls2
    assert ("gh", "api", "repos/owner/code/issues/99") in calls2

    # 3. Post-review actionable ruling on owner/kitchen#42 is read from kitchen repo and blocks merge.
    ruling = {"created_at": "2026-12-07T21:32:00Z", "html_url": "https://r/c1",
              "body": "Designer: hold up\nType: actionable\nAdd a test."}

    def fake_kitchen_ruling(cfg, *args):
        joined = " ".join(args)
        if args[:3] == ("gh", "pr", "view"):
            return SimpleNamespace(returncode=0, stdout=json.dumps(pr_open), stderr="")
        if args == ("gh", "api", "repos/owner/code"):
            return SimpleNamespace(returncode=0, stdout='{"default_branch":"main"}', stderr="")
        if "check-runs" in joined:
            return SimpleNamespace(returncode=0, stdout='[{"check_runs":[]}]', stderr="")
        if "commits/abc123/status" in joined:
            return SimpleNamespace(returncode=0, stdout=status_payload, stderr="")
        if args == ("gh", "api", "repos/owner/kitchen/issues/42"):
            return SimpleNamespace(returncode=0, stdout='{"labels":[]}', stderr="")
        if args == ("gh", "api", "repos/owner/code/issues/99"):
            return SimpleNamespace(returncode=0, stdout='{"labels":[]}', stderr="")
        if "repos/owner/kitchen/issues/42/comments" in joined:
            return SimpleNamespace(returncode=0, stdout=json.dumps([[ruling]]), stderr="")
        if "repos/owner/code/issues/99/comments" in joined:
            return SimpleNamespace(returncode=0, stdout="[[]]", stderr="")
        pytest.fail(f"unexpected call: {args}")

    monkeypatch.setattr(orchestrate, "call", fake_kitchen_ruling)
    monkeypatch.setattr(rule, "call", fake_kitchen_ruling)
    assert ding.main(["merge", "7", "abc"]) == 1
    assert "linked ticket owner/kitchen#42 has 1 post-review actionable ruling" in capsys.readouterr().err

    # 4. Genuinely cross-repo --repo owner/other binds bare Issue: #132 to owner/other (not owner/kitchen).
    pr_other = json.loads(view(head="abc123", body="Issue: #132\nTicket: owner/kitchen#42")[1]) | {"labels": []}
    calls4 = []

    def fake_cross_other(cfg, *args):
        calls4.append(args)
        joined = " ".join(args)
        if args[:3] == ("gh", "pr", "view"):
            return SimpleNamespace(returncode=0, stdout=json.dumps(pr_other), stderr="")
        if args == ("gh", "api", "repos/owner/other"):
            return SimpleNamespace(returncode=0, stdout='{"default_branch":"main"}', stderr="")
        if "check-runs" in joined:
            return SimpleNamespace(returncode=0, stdout='[{"check_runs":[]}]', stderr="")
        if "commits/abc123/status" in joined:
            return SimpleNamespace(returncode=0, stdout=status_payload, stderr="")
        if args == ("gh", "api", "repos/owner/other/issues/132"):
            return SimpleNamespace(returncode=0, stdout=json.dumps({"labels": [{"name": "hold-merge"}]}), stderr="")
        if args == ("gh", "api", "repos/owner/kitchen/issues/42"):
            return SimpleNamespace(returncode=0, stdout='{"labels":[]}', stderr="")
        pytest.fail(f"unexpected call: {args}")

    monkeypatch.setattr(orchestrate, "call", fake_cross_other)
    assert ding.main(["merge", "20", "abc", "--repo", "owner/other"]) == 1
    assert "linked ticket owner/other#132 carries hold label 'hold-merge'" in capsys.readouterr().err
    assert not any("repos/owner/kitchen/issues/132" in " ".join(c) for c in calls4)


def test_log_needs_a_ticket(tmp_path, capsys):
    args = SimpleNamespace(item=["a"], pending=[], issue=None)
    assert orchestrate.log(args, settings(tmp_path)) == 1
    assert "[log] issue" in capsys.readouterr().err


LOG_TICKET = 'repo = "o/r"\n[log]\nissue = 4'


def run_log(monkeypatch, loaded, **fields):
    calls = []
    monkeypatch.setattr(orchestrate, "call", fake_call([(0, "https://x/comment")], calls))
    args = SimpleNamespace(**{"item": ["Merged PR #1"], "pending": [], "issue": None, "force": False, **fields})
    return orchestrate.log(args, loaded), calls


def test_log_refuses_another_ticket_and_posts_nothing(tmp_path, monkeypatch, capsys):
    code, calls = run_log(monkeypatch, settings(tmp_path, LOG_TICKET), issue=23)
    err = capsys.readouterr().err
    assert code == 1 and calls == []
    assert "#4" in err and "gh issue comment" in err and "ding relay --comment" in err


def test_log_force_posts_to_another_ticket(tmp_path, monkeypatch):
    code, calls = run_log(monkeypatch, settings(tmp_path, LOG_TICKET), issue=23, force=True)
    assert code == 0 and calls[0][:4] == ("gh", "issue", "comment", "23")


@pytest.mark.parametrize("issue", [None, 4])
def test_log_posts_to_the_log_ticket(tmp_path, monkeypatch, issue):
    code, calls = run_log(monkeypatch, settings(tmp_path, LOG_TICKET), issue=issue)
    assert code == 0 and calls[0][:4] == ("gh", "issue", "comment", "4")


def test_log_without_a_log_ticket_setting_takes_any_issue(tmp_path, monkeypatch):
    code, calls = run_log(monkeypatch, settings(tmp_path, 'repo = "o/r"'), issue=23)
    assert code == 0 and calls[0][:4] == ("gh", "issue", "comment", "23")


@pytest.mark.parametrize("text, items, pending", [
    (LOG_TICKET, [""], []),
    (LOG_TICKET, [" "], ["none"]),
    (CHINESE, [""], ["无"]),
])
def test_log_entry_with_only_an_empty_pending_line_is_not_posted(tmp_path, monkeypatch, capsys, text, items, pending):
    code, calls = run_log(monkeypatch, settings(tmp_path, text), item=items, pending=pending)
    assert code == 0 and calls == []
    assert "nothing posted" in capsys.readouterr().err


def test_log_entry_with_pending_matters_is_posted(tmp_path, monkeypatch):
    code, calls = run_log(monkeypatch, settings(tmp_path, LOG_TICKET), item=[""], pending=["#5 review"])
    assert code == 0 and len(calls) == 1


@pytest.fixture
def night_log(tmp_path, monkeypatch):
    class Clock(datetime):
        moment = datetime(2026, 10, 30, 20, tzinfo=timezone.utc)

        @classmethod
        def now(cls, tz=None):
            return cls.moment

    monkeypatch.setattr(night, "datetime", Clock)
    monkeypatch.chdir(tmp_path)
    loaded = settings(tmp_path, CHINESE + '\n[night]\nheading = "总编排：用户裁定（夜令"\nclosed = "总编排：夜令结束"')
    draft = tmp_path / "orders.md"
    draft.write_text('User reply, verbatim:\n全部同意，除了 3。\n\n1. Service A may start.\n', encoding="utf-8")
    state = SimpleNamespace(config=loaded, clock=Clock, comments=[], calls=[], draft=draft, post_codes=[])

    def call(settings, *args):
        state.calls.append(args)
        if args[:3] == ("gh", "api", "graphql"):
            assert f"number={loaded.log.issue}" in args and "owner=o" in args and "name=r" in args
            payload = {"data": {"repository": {"issue": {"comments": {
                "nodes": state.comments, "pageInfo": {"hasPreviousPage": False, "startCursor": None}}}}}}
            return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")
        assert args[:4] == ("gh", "issue", "comment", "246")
        code = state.post_codes.pop(0) if state.post_codes else 0
        url = f"https://github.com/o/r/issues/246#issuecomment-{len(state.comments) + 1}"
        if not code:
            state.comments.append({"body": args[-1], "url": url})
        return SimpleNamespace(returncode=code, stdout=url, stderr="post failed" if code else "")

    monkeypatch.setattr(night, "call", call)
    monkeypatch.setattr(orchestrate, "call", call)
    state.open = lambda *options: ding.main(["night", "open", "--until", "2026-10-31T16:00:00+08:00",
                                           "--body-file", str(draft), *options])
    return state


def test_night_open_preserves_reply_and_refuses_duplicate_without_replace(night_log, capsys):
    ticket = night_log
    assert ticket.open() == 0
    assert ticket.comments[0]["body"] == (
        "总编排：用户裁定（夜令, until 2026-10-31T08:00:00Z)\n\n" + ticket.draft.read_text(encoding="utf-8"))
    assert capsys.readouterr().out.strip() == ticket.comments[0]["url"]
    assert ticket.open() == 1
    assert "already open" in capsys.readouterr().err
    assert len(ticket.comments) == 1
    assert ticket.open("--replace") == 0
    assert ticket.comments[1]["body"] == "总编排：夜令结束 at 2026-10-30T20:00:00Z"
    assert ticket.comments[2]["body"] == ticket.comments[0]["body"]


def test_night_show_and_close_use_log_comments_only(night_log, capsys):
    ticket = night_log
    assert ticket.open() == 0
    capsys.readouterr()
    ticket.comments.append({"body": "总编排：21:00 UTC\n- #42 followed order 1", "url": "https://log"})
    assert ding.main(["night", "show"]) == 0
    assert capsys.readouterr().out == ticket.comments[0]["body"] + "\n" + ticket.comments[0]["url"] + "\n"
    assert len(ticket.calls) == 3  # open reads and posts; show reads once
    assert ding.main(["night", "close"]) == 0
    assert ticket.comments[-1]["body"] == "总编排：夜令结束 at 2026-10-30T20:00:00Z"
    capsys.readouterr()
    assert ding.main(["night", "show"]) == 0
    assert capsys.readouterr().out == "no night orders open\n"
    assert ding.main(["night", "close"]) == 0
    assert len(ticket.comments) == 3


@pytest.mark.parametrize("moment", ["2026-10-31T08:00:00+00:00", "2026-10-31T09:00:00+00:00"])
def test_night_orders_expire_without_a_closing_comment(night_log, capsys, moment):
    ticket = night_log
    assert ticket.open() == 0
    ticket.clock.moment = datetime.fromisoformat(moment)
    capsys.readouterr()
    assert ding.main(["night", "show"]) == 0
    assert capsys.readouterr().out == "no night orders open\n"
    assert len(ticket.comments) == 1
    ticket.clock.moment += timedelta(hours=1)
    assert ding.main(["night", "open", "--until", "2026-11-01T08:00:00Z", "--body-file", str(ticket.draft)]) == 0
    assert len(ticket.comments) == 2


def test_night_without_orders_exits_zero(night_log, capsys):
    assert ding.main(["night", "show"]) == 0
    assert capsys.readouterr().out == "no night orders open\n"


def test_night_commands_work_without_a_night_config_section(night_log, capsys):
    settings(night_log.config.root, 'repo = "o/r"\n[log]\nissue = 246')
    assert night_log.open() == 0
    assert night_log.comments[0]["body"].startswith("Orchestrator: user decision (night orders, until ")
    assert ding.main(["night", "close"]) == 0
    assert night_log.comments[-1]["body"].startswith("Orchestrator: night orders closed at ")
    capsys.readouterr()
    assert ding.main(["night", "show"]) == 0
    assert capsys.readouterr().out == "no night orders open\n"


def test_expired_newer_orders_do_not_revive_older_orders(night_log, capsys):
    assert night_log.open() == 0
    newer = {**night_log.comments[0], "body": night_log.comments[0]["body"].replace(
        "2026-10-31T08:00:00Z", "2026-10-30T21:00:00Z")}
    night_log.comments.append(newer)
    night_log.clock.moment += timedelta(hours=2)
    capsys.readouterr()
    assert ding.main(["night", "show"]) == 0
    assert capsys.readouterr().out == "no night orders open\n"


@pytest.mark.parametrize("until, error", [
    ("tomorrow", "ISO time with timezone"),
    ("2026-10-31", "ISO time with timezone"),
    ("2026-10-31T08:00:00", "ISO time with timezone"),
    ("2026-10-30T20:00:00Z", "must be in the future"),
])
def test_night_rejects_invalid_or_expired_window_before_any_api_call(night_log, capsys, until, error):
    assert ding.main(["night", "open", "--until", until, "--body-file", str(night_log.draft)]) == 1
    assert error in capsys.readouterr().err
    assert night_log.calls == []


@pytest.mark.parametrize("body", [None, " \n"])
def test_night_rejects_missing_or_empty_body_before_any_api_call(night_log, body):
    if body is None:
        night_log.draft.unlink()
    else:
        night_log.draft.write_text(body)
    assert night_log.open() == 1
    assert night_log.calls == []


@pytest.mark.parametrize("codes, posted", [([1], 1), ([0, 1], 2)])
def test_night_replace_reports_post_failure_and_stops(night_log, capsys, codes, posted):
    assert night_log.open() == 0
    capsys.readouterr()
    night_log.post_codes = codes
    assert night_log.open("--replace") == 1
    assert "post failed" in capsys.readouterr().err
    assert len(night_log.comments) == posted


def test_night_searches_backwards_only_until_latest_marker(night_log, monkeypatch, capsys):
    assert night_log.open() == 0
    orders = night_log.comments[0]
    calls = []
    pages = [([{"body": "routine log", "url": "https://log"}] * 100, True, "older"), ([orders], True, "oldest")]

    def read(settings, *args):
        calls.append(args)
        nodes, previous, cursor = pages.pop(0)
        return SimpleNamespace(returncode=0, stdout=json.dumps({"data": {"repository": {"issue": {"comments": {
            "nodes": nodes, "pageInfo": {"hasPreviousPage": previous, "startCursor": cursor}}}}}}))

    monkeypatch.setattr(night, "call", read)
    capsys.readouterr()
    assert ding.main(["night", "show"]) == 0
    assert orders["url"] in capsys.readouterr().out
    assert len(calls) == 2 and "before=older" in calls[1]
    assert all(args[:3] == ("gh", "api", "graphql") for args in calls)


@pytest.mark.parametrize("payload, code", [({}, 1), ({"errors": ["denied"]}, 0), ({"data": {"repository": None}}, 0)])
def test_night_read_errors_are_not_treated_as_no_orders(night_log, monkeypatch, capsys, payload, code):
    monkeypatch.setattr(night, "call", lambda *args: SimpleNamespace(returncode=code, stdout=json.dumps(payload), stderr="denied"))
    assert night_log.open() == 1
    assert "cannot read night orders" in capsys.readouterr().err
    assert night_log.comments == []


def test_malformed_order_time_does_not_allow_a_duplicate_open(night_log, capsys):
    assert night_log.open() == 0
    night_log.comments[0]["body"] = night_log.comments[0]["body"].replace("2026-10-31T08:00:00Z", "tomorrow")
    assert night_log.open() == 1
    assert "cannot read night orders" in capsys.readouterr().err
    assert len(night_log.comments) == 1


def test_night_defaults_and_missing_log_issue(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    loaded = settings(tmp_path)
    assert loaded.night.heading == "Orchestrator: user decision (night orders"
    assert loaded.night.closed == "Orchestrator: night orders closed"
    assert ding.main(["night", "show"]) == 1
    assert "[log] issue" in capsys.readouterr().err


def test_live_tmux_jobs_count_as_running_but_shells_and_dead_panes_do_not():
    panes = ("ding-issue235-r3-8|0|python\n"
             "ding-issue193-B008-audit|1|sh\n"
             "issue209-stage1-concurrency8-r2|0|bash\n"
             "ding-issue272-a-v2-xhigh-full|0|python\n"
             "download_model|0|python\n")
    assert watch.tmux_issues(panes, config.Config(root=Path("/r"))) == {235, 272}


LAUNCHER = "claude:local_11111111-2222-4333-8444-555555555555"
LAUNCH_PANES = "ding-t1-sweep|0|python|{pid}\n"


def init_checkout(path):
    path.mkdir(parents=True)
    run_git(path, "init", "-q", "-b", "main")
    run_git(path, "commit", "-q", "--allow-empty", "-m", "first")
    return path


@pytest.fixture
def kitchen(tmp_path):
    return init_checkout(tmp_path / "kitchen")


@pytest.fixture
def launched_job(tmp_path, monkeypatch, kitchen):
    """Starts a running `ding run` registered by LAUNCHER in a directory, as `ding launch` execs it in its tmux pane,
    and returns the tmux panes listing that shows it."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    comment = {"issue_url": "https://api.github.com/repos/o/r/issues/26", "created_at": "2026-10-28T10:00:00Z",
               "body": f"In progress\n\nClaude owner: {LAUNCHER.removeprefix('claude:')}\n"}
    old = {**comment, "issue_url": "https://api.github.com/repos/o/r/issues/9",
           "body": "Claude owner: local_99999999-2222-4333-8444-555555555555\n"}
    issues = [{"number": 26, "body": "", "created_at": "2026-10-28T09:00:00Z"},
              {"number": 9, "body": "", "created_at": "2026-10-20T09:00:00Z"}]
    monkeypatch.setattr(ding, "gh_records", lambda resource: issues if "/issues?" in resource else [old, comment])
    lookups = []
    real = ding.issue_map
    monkeypatch.setattr(ding, "issue_map", lambda repo=None: lookups.append(repo) or real(repo))
    stack = contextlib.ExitStack()

    def start(cwd=kitchen):
        monkeypatch.chdir(cwd)
        stack.enter_context(ding.registered_run(LAUNCHER, tmp_path / "exit.jsonl"))
        return LAUNCH_PANES.format(pid=os.getpid())

    start.lookups = lookups
    with stack:
        yield start


def test_launch_job_without_issue_in_its_name_belongs_to_the_ticket_its_session_owns(launched_job, kitchen):
    assert watch.tmux_issues(launched_job(), config.Config(root=kitchen), "o/r") == {26}


def test_launch_job_from_a_worktree_of_the_kitchen_checkout_belongs_to_the_kitchen(launched_job, kitchen, tmp_path):
    run_git(kitchen, "worktree", "add", "-q", str(tmp_path / "wt"))
    assert watch.tmux_issues(launched_job(tmp_path / "wt"), config.Config(root=kitchen), "o/r") == {26}


def test_launch_job_from_the_code_checkout_of_a_split_kitchen_belongs_to_the_kitchen(launched_job, kitchen, tmp_path):
    code = init_checkout(tmp_path / "code")
    run_git(code, "worktree", "add", "-q", str(tmp_path / "code-wt"))
    loaded = config.Config(root=kitchen, code_root=code)
    assert watch.tmux_issues(launched_job(tmp_path / "code-wt"), loaded, "o/r") == {26}


def test_another_projects_live_job_adds_no_ticket_and_costs_no_lookup(launched_job, kitchen, tmp_path):
    other = init_checkout(tmp_path / "other")
    assert watch.tmux_issues(launched_job(other), config.Config(root=kitchen), "o/r") == set()
    assert launched_job.lookups == []


def test_job_started_outside_any_checkout_is_not_the_kitchens(launched_job, kitchen, tmp_path):
    (tmp_path / "plain").mkdir()
    assert watch.tmux_issues(launched_job(tmp_path / "plain"), config.Config(root=kitchen), "o/r") == set()
    assert launched_job.lookups == []


def test_launch_job_name_with_issue_wins_and_needs_no_lookup(launched_job, kitchen):
    pane = launched_job().replace("t1-sweep", "t1-issue9-sweep")
    assert watch.tmux_issues(pane, config.Config(root=kitchen), "o/r") == {9}
    assert launched_job.lookups == []


def test_named_pane_whose_run_is_another_kitchens_is_not_counted(launched_job, kitchen, tmp_path):
    other = init_checkout(tmp_path / "other")
    pane = launched_job(other).replace("t1-sweep", "train-issue43-x")
    assert watch.tmux_issues(pane, config.Config(root=kitchen), "o/r") == set()


def test_named_pane_without_a_run_still_counts(launched_job, kitchen):
    pane = LAUNCH_PANES.format(pid=os.getpid() + 1).replace("t1-sweep", "train-issue43-x")
    assert watch.tmux_issues(pane, config.Config(root=kitchen), "o/r") == {43}


def test_pane_matching_no_live_run_is_not_attributed(launched_job, kitchen):
    launched_job()
    assert watch.tmux_issues(LAUNCH_PANES.format(pid=os.getpid() + 1), config.Config(root=kitchen), "o/r") == set()


def test_registered_run_that_has_ended_is_not_attributed(monkeypatch, launched_job, kitchen):
    pane = launched_job()
    monkeypatch.setattr(ding, "run_state", lambda run: "lost")
    assert watch.tmux_issues(pane, config.Config(root=kitchen), "o/r") == set()


def test_stale_sees_a_launched_job_by_its_session_not_its_name(idle_ticket, launched_job, kitchen):
    ticket = idle_ticket
    ticket.clock.moment += timedelta(hours=6)
    ticket.config = config.Config(root=kitchen, repo="o/r")
    ticket.panes = launched_job()
    assert watch.stale(ticket.config, "o/r", ticket.config.root, 6, set(), set()) == []


def test_board_running_reads_only_the_session_table():
    output = ("NAME\tCWD\tSTATUS\tISSUE\tHEAD\tRUN\n"
              "a\t/r\tactive\t#3,#5\thead\trunning\n"
              "b\t/r\tidle\t#4\thead\texited(0)\n"
              "\nUNWRAPPED_PID\tCPU%\tAGE_SECONDS\tTMUX_SESSION\tissue9\trunning\n")
    assert watch.board_running(output) == {3, 5}


def test_second_watch_on_the_same_state_exits(tmp_path):
    state = tmp_path / "watch.json"
    args = SimpleNamespace(state=state, checkout=None, since=None, skip_issue=[])
    with (tmp_path / "watch.lock").open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert watch.watch(args, settings(tmp_path, 'repo = "o/r"')) == 3
    assert not state.exists()


def comment(number, body):
    return {"issue_url": f"https://api.github.com/repos/o/r/issues/{number}", "body": body,
            "created_at": "2026-10-14T09:00:00Z", "updated_at": "2026-10-14T09:00:00Z", "html_url": f"u{number}"}


@pytest.mark.parametrize("text, verifier, user", [
    (None, "## Verifier: checked before the run\npass", "I filled in the review"),
    (CHINESE, "## 核查：运行前核对\n通过", "我填好了复核"),
])
def test_verifier_comments_are_listed_without_waking(tmp_path, monkeypatch, text, verifier, user):
    loaded = settings(tmp_path, text)
    comments = [comment(272, verifier), comment(234, user)]
    monkeypatch.setattr(watch, "gh", lambda path: comments if "/issues/comments" in path and "page=1" in path else [])
    found = watch.collect(loaded, "o/r", "2026-10-14T08:00:00Z", "2026-10-14T08:00:00Z", set(), set())
    roles = loaded.roles
    assert [(line.split(":")[0].split(" (")[0], wakes) for _, line, wakes in found] == [
        (f"#234 {roles.user} comment", True), (f"#272 {roles.verifier} comment", False)]


def executor(block):
    return block + "\n\nCodex session: 00000000-0000-4000-8000-000000000001"


@pytest.mark.parametrize("block, waiting_user, wakes", [
    ("Status: in progress\nWaiting on: none\nKey numbers: 1\nNext: run", False, False),
    ("Status: in progress\nWaiting on: Designer, for the prompt\nKey numbers: 1\nNext: wait", False, True),
    ("Status: done\nWaiting on: none\nKey numbers: 1\nNext: merge", False, True),
    ("Status: waiting on user\nWaiting on: User\nKey numbers: 1\nNext: wait", True, False),
    ("Status: waiting on user\nWaiting on: User to approve; Orchestrator to merge PR #3\nKey numbers: 1\nNext: merge",
     True, True),
    ("Status: blocked\nWaiting on: none\nKey numbers: 1\nNext: fix", True, True),
])
def test_executor_comments_wake_by_status_and_waiting_on(tmp_path, block, waiting_user, wakes):
    loaded = settings(tmp_path)
    assert watch.signer(executor(block), loaded) == "Executor"
    assert watch.executor_wakes(executor(block), waiting_user, loaded) is wakes


def test_chinese_status_words_and_full_width_colons(tmp_path):
    loaded = settings(tmp_path, CHINESE)
    body = executor("状态：进行中\n在等：总设计，要提示词\n关键数字：1\n下一步：等")
    assert watch.executor_wakes(body, False, loaded)
    assert watch.summary(body, loaded) == "状态：进行中; 在等：总设计，要提示词"
    assert not watch.executor_wakes(executor("状态: 进行中\n在等: 无\n关键数字: 1\n下一步: 跑"), False, loaded)


def test_an_awaiting_user_ticket_wakes_when_the_comment_also_waits_on_the_kitchen(tmp_path):
    # #209 issuecomment-6179869282: still waiting on the user, but also asking the orchestrator to merge
    loaded = settings(tmp_path, CHINESE)
    body = executor("状态: 等用户\n在等: 用户批准说话人 1,329 次单次作答；总编排重审合入 PR #314\n关键数字: 0\n下一步: 合入")
    assert watch.executor_wakes(body, True, loaded)
    assert not watch.executor_wakes(executor("状态: 等用户\n在等: 用户批准\n关键数字: 0\n下一步: 等"), True, loaded)


@pytest.fixture
def tree(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "work.py").write_text("import os\n\n\ndef reserve(key):\n    if key:\n        raise ValueError(key)\n\n\nclass Ledger:\n    pass\n")
    return tmp_path


def check(draft, tree, tolerance=0):
    return refs.check(draft, refs.Source("HEAD", tree), tolerance)


def test_line_reference_must_hold_the_name_beside_it(tree):
    findings, notes, checked = check("`pkg/work.py:9` holds `Ledger`; `pkg/work.py:6` holds `Ledger`", tree)
    assert checked == 2 and notes == []
    assert len(findings) == 1 and findings[0].startswith("line 1 `pkg/work.py:6`") and "`Ledger`" in findings[0]
    assert check("`pkg/work.py:5-6` uses `key`", tree)[0] == []


def test_name_of_the_enclosing_function_counts_and_tolerance_widens(tree):
    assert check("`pkg/work.py:6` in `reserve` refuses", tree)[0] == []
    assert check("`pkg/work.py:5` has `raise`", tree)[0] != []
    assert check("`pkg/work.py:5` has `raise`", tree, tolerance=1)[0] == []


def test_reference_beyond_the_file_or_to_a_missing_file(tree):
    findings, notes, checked = check("`pkg/work.py:99` and `pkg/gone.py:1`", tree)
    assert findings == ["line 1 `pkg/work.py:99`: beyond the end of the file (10 lines)"]
    assert notes == ["line 1 `pkg/gone.py:1`: no such file, or several files share the name; not checked"]
    assert checked == 1


def test_names_far_from_the_reference_and_times_in_prose_are_ignored(tree):
    assert check("`pkg/work.py:9` was there before 07:47, see also the notes on `Missing`", tree) == ([], [], 1)


def test_sha256_prefix_and_suffix_are_checked_against_the_cited_file(tree):
    digest = hashlib.sha256((tree / "pkg" / "work.py").read_bytes()).hexdigest()
    assert check(f"`pkg/work.py` sha256 `{digest[:8]}…{digest[-4:]}`", tree)[0] == []
    findings, _, checked = check(f"`pkg/work.py` sha256 `{digest[:7]}0`", tree)
    assert checked == 1 and findings and "sha256" in findings[0]
    findings, notes, checked = check(f"sha256 `{digest[:8]}`", tree)
    assert (findings, checked) == ([], 0) and len(notes) == 1


def test_check_refs_command_reports_and_exits_nonzero_on_findings(tree, capsys):
    draft = tree / "draft.md"
    draft.write_text("`pkg/work.py:6` holds `Ledger`\n")
    assert ding.main(["check-refs", str(draft), "--root", str(tree)]) == 1
    captured = capsys.readouterr()
    report = json.loads(captured.out)
    assert {key: report[key] for key in ("checked", "findings", "unchecked", "by_kind")} == {
        "checked": 1, "findings": 1, "unchecked": 0, "by_kind": {"file:line": 1}}
    assert report["wrong"][0].startswith("line 1 `pkg/work.py:6`")
    assert "checked 1 references (1 file:line): 1 wrong, 0 not checked" in captured.err


@pytest.fixture
def ticket_draft(tree, tmp_path, monkeypatch):
    """`ding ticket` run offline from a repo whose gh calls are doubles."""
    (tmp_path / config.FILE).write_text('repo = "o/r"\n', encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    state = SimpleNamespace(calls=[], gh=[], draft=tmp_path / "ticket.md")

    def run(text, *options, responses=((0, "https://github.com/o/r/issues/7\n"),)):
        state.draft.write_text(text, encoding="utf-8")
        monkeypatch.setattr(ticket, "call", fake_call(list(responses), state.calls))
        monkeypatch.setattr(ding, "gh_json", lambda arguments: state.gh.append(arguments) or (
            {"number": 8, "id": 800} if arguments[1] == "repos/o/r/issues" else {}))
        return ding.main(["ticket", str(state.draft), "--title", "Add it", "--root", str(tree), "--offline", *options])

    return state, run


def test_ticket_posts_a_draft_whose_references_hold(ticket_draft, capsys):
    state, run = ticket_draft
    assert run("Do it in `pkg/work.py:9` holds `Ledger`\n") == 0
    assert state.calls == [("gh", "issue", "create", "--repo", "o/r", "--title", "Add it", "--body-file",
                            str(state.draft))]
    assert capsys.readouterr().out == "https://github.com/o/r/issues/7\n"


def test_ticket_refuses_a_wrong_reference_and_creates_nothing(ticket_draft, capsys):
    state, run = ticket_draft
    assert run("`pkg/work.py:6` holds `Ledger`\n") == 1
    err = capsys.readouterr().err
    assert "wrong: line 1 `pkg/work.py:6`" in err and "Nothing posted" in err
    assert state.calls == [] and state.gh == []
    assert run("`pkg/work.py:6` holds `Ledger`\n", "--parent", "5") == 1
    assert state.calls == [] and state.gh == []


def test_ticket_refuses_an_empty_draft_and_reports_a_gh_failure(ticket_draft, capsys):
    state, run = ticket_draft
    assert run("\n") == 1 and "is empty" in capsys.readouterr().err and state.calls == []
    assert run("plain text\n", responses=((1, ""),)) == 1
    assert "gh issue create failed: boom" in capsys.readouterr().err


def test_ticket_parent_opens_a_sub_ticket_with_the_parent_line(ticket_draft, capsys):
    state, run = ticket_draft
    assert run("Do it in `pkg/work.py:9` holds `Ledger`\n", "--parent", "5") == 0
    assert state.calls == []
    assert state.gh[0][-4:] == ["-f", "title=Add it", "-f", "body=Parent: #5\n\nDo it in `pkg/work.py:9` holds `Ledger`\n"]
    assert state.gh[1] == ["api", "repos/o/r/issues/5/sub_issues", "-X", "POST", "-F", "sub_issue_id=800"]
    assert capsys.readouterr().out == "https://github.com/o/r/issues/8\n"


def test_ticket_show_recent_is_opt_in(ticket_draft, monkeypatch, capsys):
    from dkitchen import ticket
    state, _ = ticket_draft
    recent_calls = []
    recent = [
        {"number": 2527, "title": "Sibling upload task", "updated_at": "2026-12-10T10:00:00Z"},
        {"number": 5, "title": "Parent ticket", "updated_at": "2026-12-10T09:00:00Z"},
    ]
    monkeypatch.setattr(ding, "recent_open_issues", lambda repo, *, hours=24: (
        recent_calls.append((repo, hours)) or recent))
    monkeypatch.setattr(refs, "check_refs", lambda args, emit_json=False: 0)
    monkeypatch.setattr(ticket, "call", fake_call([(0, "https://github.com/o/r/issues/7\n"),
                                                   (0, "https://github.com/o/r/issues/8\n"),
                                                   (0, "https://github.com/o/r/issues/9\n")], state.calls))
    state.draft.write_text("Plain body\n", encoding="utf-8")

    # Default `ding ticket` does NOT query recent open issues.
    assert ding.main(["ticket", str(state.draft), "--title", "Default task"]) == 0
    assert recent_calls == []
    assert "recent open issues" not in capsys.readouterr().err

    # Opt-in `--show-recent` prints 24h open issues on stderr.
    assert ding.main(["ticket", str(state.draft), "--title", "Recent task", "--show-recent"]) == 0
    captured = capsys.readouterr()
    assert captured.out == "https://github.com/o/r/issues/8\n"
    assert recent_calls == [("o/r", 24)]
    assert "recent open issues in o/r (last 24h):" in captured.err
    assert "#2527 Sibling upload task" in captured.err

    # `--offline` skips recent open issues even with `--show-recent`.
    assert ding.main(["ticket", str(state.draft), "--title", "Offline task", "--show-recent", "--offline"]) == 0
    assert len(recent_calls) == 1
    assert "recent open issues" not in capsys.readouterr().err


GITHUB = {
    "repos/o/r/issues/433": {"number": 433},
    "repos/o/r/issues/543": {"number": 543, "pull_request": {}},
    "repos/o/r/issues/comments/111": {"issue_url": "https://api.github.com/repos/o/r/issues/433"},
    "repos/o/r/issues/comments/222": {"issue_url": "https://api.github.com/repos/o/r/issues/535"},
}


def fake_github(path):
    if path == "repos/o/r/issues/9":
        raise RuntimeError("HTTP 502")
    return GITHUB.get(path)


def test_tickets_prs_and_comment_links_are_checked_against_github(tree):
    github = refs.GitHub("o/r", fake_github)
    counts = {}
    draft = ("见 #433 和 PR#543；#544 不存在，PR #433 不是 PR\n"
             "https://github.com/o/r/issues/433#issuecomment-111 https://github.com/o/r/issues/433#issuecomment-222\n"
             "https://github.com/o/r/pull/543 https://github.com/o/r/issues/543 #9")
    findings, notes, checked = refs.check(draft, refs.Source("HEAD", tree), 0, github, counts)
    assert findings == [
        "line 1 ticket #544: o/r#544 does not exist",
        "line 1 PR PR #433: o/r#433 is an issue, not a PR",
        "line 2 comment link https://github.com/o/r/issues/433#issuecomment-222: comment issuecomment-222 "
        "belongs to #535, not #433",
        "line 3 ticket link https://github.com/o/r/issues/543: o/r#543 is a PR; its link is /pull/543",
    ]
    assert notes == ["line 3 ticket #9: not checked (HTTP 502)"]
    assert counts == {"ticket": 2, "PR": 2, "comment link": 2, "PR link": 1, "ticket link": 1}
    assert checked == 8


def test_bare_line_references_are_checked_and_offline_lists_tickets(tree):
    findings, notes, checked = refs.check("pkg/work.py:99 改了；见 #433", refs.Source("HEAD", tree), 0)
    assert findings == ["line 1 `pkg/work.py:99`: beyond the end of the file (10 lines)"]
    assert notes == ["line 1 ticket #433: not checked (GitHub checks are off (--offline))"]
    assert checked == 1


def test_log_issue_must_be_positive(capsys):
    with pytest.raises(SystemExit) as exc:
        ding.main(["log", "--item", "a", "--issue", "0"])
    assert exc.value.code == 2


@pytest.mark.parametrize("text", [None, CHINESE])
def test_a_quoted_session_signature_signs_nothing(tmp_path, text):
    loaded = settings(tmp_path, text)
    roles = loaded.roles
    verifier = (f"## {roles.verifier}{roles.separator}#272 run request check\n\n"
                "| request body | ok: it starts with the status block and contains `Codex session:` |\n")
    assert watch.signer(verifier, loaded) == roles.verifier
    assert watch.signer("I checked it; the body has `Codex session:` in it.", loaded) == roles.user
    assert watch.signer("Quoting `Claude session:` signs nothing.", loaded) == roles.user
    assert watch.signer("Status: done\nWaiting on: none\n\nClaude session: impl", loaded) == roles.executor
    assert watch.signer(executor("Status: done\nWaiting on: none\nKey numbers: 1\nNext: merge"), loaded) == roles.executor


RULING = CHINESE + """
[rule]
type_label = "类型"
types = ["可执行", "方案，等用户", "记录"]
notify = "#{ticket} 已答复，见票 {url}"
"""
REPLY = "总设计：结论\n类型：可执行\n\n正文 见 `pkg/work.py:9` holds `Ledger`\n"
URL = "https://github.com/o/r/issues/42#issuecomment-900"


def comment_pages(*bodies):
    return 0, json.dumps([[{"id": 100 + index, "body": body, "created_at": f"2026-10-28T0{index}:00:00Z",
                            "html_url": f"https://github.com/o/r/issues/42#issuecomment-{100 + index}"}
                           for index, body in enumerate(bodies)]])


@pytest.fixture
def ruling(tree, tmp_path, monkeypatch):
    """`ding rule` run offline in a Chinese-vocabulary repo whose gh and ding send are doubles."""
    (tmp_path / config.FILE).write_text(RULING, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    state = SimpleNamespace(calls=[], sends=[], sent_after=[], send_code=0, draft=tmp_path / "draft.md")
    state.draft.write_text(REPLY, encoding="utf-8")

    def run(responses, *options, text=None):
        if text is not None:
            state.draft.write_text(text, encoding="utf-8")
        monkeypatch.setattr(rule, "call", fake_call(list(responses), state.calls))
        return real_main(["rule", "42", str(state.draft), "--root", str(tree), "--offline", *options])

    real_main = ding.main

    def main(argv):
        if argv[0] != "send":
            return real_main(argv)
        state.sends.append(argv)
        state.sent_after.append(len(state.calls))
        print("started")
        return state.send_code

    monkeypatch.setattr(ding, "main", main)

    state.run = run
    return state


def test_rule_posts_and_prints_only_the_url(ruling, capsys):
    assert ruling.run([comment_pages("用户：请裁定", "核查：通过"), (0, URL + "\n")], "--reply-to", "101",
                      "--no-notify") == 0
    captured = capsys.readouterr()
    assert captured.out == URL + "\n"
    assert "latest comment" not in captured.err
    assert ruling.calls[0][:4] == ("gh", "api", "--paginate", "--slurp")
    assert ruling.calls[1] == ("gh", "issue", "comment", "42", "--repo", "o/r", "--body-file", str(ruling.draft))
    assert ruling.sends == []


DEFAULT_SEND = ["send", "o/r#42", "--from", "总设计", "--message", f"#42 已答复，见票 {URL}\n总设计：结论"]


def test_an_actionable_ruling_tells_the_ticket_executor_after_posting(ruling, capsys):
    assert ruling.run([comment_pages("用户：请裁定"), (0, URL)]) == 0
    captured = capsys.readouterr()
    assert captured.out == URL + "\n" and "started" in captured.err
    assert ruling.sends == [DEFAULT_SEND] and ruling.sent_after == [2]
    assert ruling.calls[1][:3] == ("gh", "issue", "comment")


def test_no_notify_tells_nobody(ruling, capsys):
    assert ruling.run([comment_pages("用户：请裁定"), (0, URL)], "--no-notify") == 0
    assert capsys.readouterr().out == URL + "\n" and ruling.sends == []


def test_a_failed_default_notification_keeps_the_comment_and_names_no_notify(ruling, capsys):
    ruling.send_code = 1
    assert ruling.run([comment_pages("用户：请裁定"), (0, URL)]) == 1
    captured = capsys.readouterr()
    assert captured.out == URL + "\n" and ruling.sends == [DEFAULT_SEND]
    assert f"posted {URL}, but the notification to #42 failed" in captured.err
    assert "the comment stays" in captured.err and "--no-notify" in captured.err and "by hand" not in captured.err


@pytest.mark.parametrize("options", [[], ["--notify", "#42"]])
def test_a_ruling_queued_without_a_waiter_succeeds_and_says_not_to_resend(ruling, capsys, options):
    ruling.send_code = ding.NO_LISTENER_EXIT
    assert ruling.run([comment_pages("用户：请裁定"), (0, URL)], *options) == 0
    captured = capsys.readouterr()
    assert captured.out == URL + "\n" and ruling.sends == [DEFAULT_SEND]
    assert f"posted {URL}; queued in the inbox of #42" in captured.err and "Do not resend" in captured.err
    assert "failed" not in captured.err


def test_rule_without_reply_to_shows_the_latest_comment(ruling, capsys):
    assert ruling.run([comment_pages("用户：请裁定", "核查：通过\n第二行"), (0, URL)]) == 0
    captured = capsys.readouterr()
    assert captured.out == URL + "\n"
    assert "latest comment on #42: 2026-10-28T01:00:00Z '核查：通过'" in captured.err


@pytest.mark.parametrize("text, message", [
    ("核查：结论\n类型：可执行\n", "line 1 must start with '总设计：'"),
    ("总设计：结论\n", "line 2 must start with '类型：'"),
    ("总设计：结论\n正文\n类型：可执行\n", "line 2 must start with '类型：'"),
    ("总设计：结论\n类型：大概可以\n", "must be one of: 可执行, 方案，等用户, 记录"),
])
def test_rule_stops_when_the_first_two_lines_are_wrong(ruling, capsys, text, message):
    assert ruling.run([], text=text) == 1
    assert message in capsys.readouterr().err
    assert ruling.calls == [] and ruling.sends == []


def test_rule_accepts_each_type(ruling, capsys):
    for kind in ("方案，等用户", "记录"):
        assert ruling.run([comment_pages("用户：问"), (0, URL)], text=f"总设计：结论\n类型：{kind}\n") == 0
    assert ruling.sends == []


@pytest.mark.parametrize("setting, kind, sends", [
    ("notify_types = []", "可执行", 0),
    ('notify_types = ["记录"]', "记录", 1),
    ('notify_types = ["记录"]', "可执行", 0),
    ('notify_types = ["可执行", "方案，等用户"]', "方案，等用户", 1),
])
def test_notify_types_choose_which_rulings_tell_the_executor(ruling, tmp_path, capsys, setting, kind, sends):
    (tmp_path / config.FILE).write_text(RULING + setting + "\n", encoding="utf-8")
    assert ruling.run([comment_pages("用户：问"), (0, URL)], text=f"总设计：结论\n类型：{kind}\n") == 0
    assert len(ruling.sends) == sends and all(send[1] == "o/r#42" for send in ruling.sends)


def test_rule_stops_on_a_wrong_reference_and_posts_nothing(ruling, capsys):
    assert ruling.run([], text="总设计：结论\n类型：可执行\n`pkg/work.py:6` holds `Ledger`\n") == 1
    captured = capsys.readouterr()
    assert "wrong: line 3 `pkg/work.py:6`" in captured.err and "Nothing posted" in captured.err
    assert captured.out == "" and ruling.calls == [] and ruling.sends == []


def test_rule_stops_when_a_comment_came_after_the_one_answered(ruling, capsys):
    pages = comment_pages("用户：请裁定", "用户：补充一点", "核查：新数字")
    link = "https://github.com/o/r/issues/42#issuecomment-100"
    assert ruling.run([pages], "--reply-to", link, "--notify", "#42") == 1
    captured = capsys.readouterr()
    assert captured.out == "" and len(ruling.calls) == 1 and ruling.sends == []
    assert "newer: https://github.com/o/r/issues/42#issuecomment-101 '用户：补充一点'" in captured.err
    assert "newer: https://github.com/o/r/issues/42#issuecomment-102 '核查：新数字'" in captured.err
    assert "--force" in captured.err


def test_rule_force_posts_despite_newer_comments(ruling, capsys):
    assert ruling.run([comment_pages("用户：请裁定", "用户：补充一点"), (0, URL)], "--reply-to", "100", "--force") == 0
    captured = capsys.readouterr()
    assert captured.out == URL + "\n" and "posting anyway" in captured.err


@pytest.mark.parametrize("reply_to, message", [
    ("999", "comment 999 is not among"),
    ("https://github.com/o/r/issues/43#issuecomment-100", "is not on o/r#42"),
    ("https://github.com/o/r/issues/42", "not an issue comment link"),
])
def test_rule_refuses_a_reply_target_that_is_not_on_the_ticket(ruling, capsys, reply_to, message):
    assert ruling.run([comment_pages("用户：请裁定")], "--reply-to", reply_to) == 1
    assert message in capsys.readouterr().err and len(ruling.calls) <= 1


def test_rule_reports_a_failed_notification_but_keeps_the_comment(ruling, capsys):
    ruling.send_code = 1
    assert ruling.run([comment_pages("用户：请裁定"), (0, URL)], "--reply-to", "100", "--notify", "#42") == 1
    captured = capsys.readouterr()
    assert captured.out == URL + "\n"
    assert "the comment stays" in captured.err and "failed" in captured.err
    assert "ding delivery ID" in captured.err and "Do not repost" in captured.err
    assert ruling.sends == [DEFAULT_SEND]
    assert [call[:3] for call in ruling.calls] == [("gh", "api", "--paginate"), ("gh", "issue", "comment")]


def test_rule_notifies_a_codex_session_and_keeps_stdout_clean(ruling, capsys):
    assert ruling.run([comment_pages("用户：请裁定"), (0, URL)], "--notify", "00000000-0000-4000-8000-000000000001") == 0
    captured = capsys.readouterr()
    assert captured.out == URL + "\n" and "started" in captured.err
    assert [send[:2] for send in ruling.sends] == [["send", "00000000-0000-4000-8000-000000000001"]]


def test_rule_refuses_a_claude_session_before_posting(ruling, capsys):
    assert ruling.run([], "--notify", "uds:/tmp/cc-socks/1.sock") == 1
    assert "SendMessage address" in capsys.readouterr().err
    assert ruling.calls == [] and ruling.sends == []


def test_rule_reports_a_failed_post_and_a_non_url_answer(ruling, capsys):
    assert ruling.run([comment_pages("用户：问"), (1, "")]) == 1
    assert "comment failed: boom" in capsys.readouterr().err
    assert ruling.run([comment_pages("用户：问"), (0, "created\n")], "--notify", "#42") == 1
    assert "did not print a comment link" in capsys.readouterr().err and ruling.sends == []


BODY = "票面\n第二行\n"


def test_edit_body_writes_only_over_the_baseline_and_verifies(ruling, tmp_path, capsys):
    base = tmp_path / "base.md"
    base.write_text(BODY, encoding="utf-8")
    new = "新票面 `pkg/work.py:9` holds `Ledger`\n"
    responses = [(0, BODY.replace("\n", "\r\n") + "\n"), (0, "https://github.com/o/r/issues/42\n"), (0, new)]
    assert ruling.run(responses, "--edit-body", "--base", str(base), text=new) == 0
    assert capsys.readouterr().out == "https://github.com/o/r/issues/42\n"
    assert ruling.sends == []
    assert ruling.calls[0] == ("gh", "api", "repos/o/r/issues/42", "--jq", ".body")
    assert ruling.calls[1] == ("gh", "issue", "edit", "42", "--repo", "o/r", "--body-file", str(ruling.draft))


def test_edit_body_tells_only_an_explicit_notify(ruling, tmp_path, capsys):
    base = tmp_path / "base.md"
    base.write_text(BODY, encoding="utf-8")
    new = REPLY
    for options, sends in ((["--no-notify"], []), (["--notify", "#42"], ["o/r#42"])):
        ruling.sends.clear()
        responses = [(0, BODY), (0, "https://github.com/o/r/issues/42\n"), (0, new)]
        assert ruling.run(responses, "--edit-body", "--base", str(base), *options, text=new) == 0
        assert [send[1] for send in ruling.sends] == sends
    ruling.sends.clear()
    responses = [(0, BODY), (0, "https://github.com/o/r/issues/42\n"), (0, new)]
    assert ruling.run(responses, "--edit-body", "--base", str(base), text=new) == 0
    assert ruling.sends == []


def test_edit_body_stops_when_the_body_changed(ruling, tmp_path, capsys):
    base = tmp_path / "base.md"
    base.write_text(BODY, encoding="utf-8")
    assert ruling.run([(0, "票面\n别人改了\n")], "--edit-body", "--base", str(base), text="新票面\n") == 1
    captured = capsys.readouterr()
    assert "+别人改了" in captured.err and "Nothing edited" in captured.err and len(ruling.calls) == 1


def test_edit_body_reports_a_body_that_reads_back_differently(ruling, tmp_path, capsys):
    base = tmp_path / "base.md"
    base.write_text(BODY, encoding="utf-8")
    responses = [(0, BODY), (0, "https://github.com/o/r/issues/42\n"), (0, "新票面 被改了\n")]
    assert ruling.run(responses, "--edit-body", "--base", str(base), text="新票面\n") == 1
    captured = capsys.readouterr()
    assert captured.out == "" and "read back differs" in captured.err


@pytest.mark.parametrize("options, error", [
    (["--edit-body"], "--edit-body and --base go together"),
    (["--base", "x"], "--edit-body and --base go together"),
    (["--edit-body", "--base", "x", "--reply-to", "1"], "belong to comments"),
    (["--force"], "--force goes with --reply-to"),
    (["--notify", "#42", "--no-notify"], "not allowed with argument --notify"),
])
def test_rule_option_combinations(capsys, options, error):
    with pytest.raises(SystemExit) as exc:
        ding.main(["rule", "42", "draft.md", *options])
    assert exc.value.code == 2 and error in capsys.readouterr().err


def test_check_refs_reports_each_draft_and_fails_when_any_is_wrong(tree, capsys):
    good, bad = tree / "good.md", tree / "bad.md"
    good.write_text("`pkg/work.py:9` holds `Ledger`\n")
    bad.write_text("`pkg/work.py:6` holds `Ledger`\n")
    assert ding.main(["check-refs", str(good), "--root", str(tree)]) == 0
    assert "draft" not in json.loads(capsys.readouterr().out)
    assert ding.main(["check-refs", str(good), str(bad), str(good), "--root", str(tree)]) == 1
    captured = capsys.readouterr()
    reports = [json.loads(line) for line in captured.out.splitlines()]
    assert [(r["draft"], r["findings"]) for r in reports] == [(str(good), 0), (str(bad), 1), (str(good), 0)]
    assert f"wrong: {bad}: line 1 `pkg/work.py:6`" in captured.err
    assert f"{good}: checked 1 references (1 file:line): 0 wrong" in captured.err


def test_check_refs_keeps_going_past_an_unreadable_draft(tree, capsys):
    good = tree / "good.md"
    good.write_text("`pkg/work.py:9` holds `Ledger`\n")
    assert ding.main(["check-refs", str(tree / "missing.md"), str(good), "--root", str(tree)]) == 2
    captured = capsys.readouterr()
    assert "missing.md" in captured.err and json.loads(captured.out)["draft"] == str(good)


def test_rule_notify_types_may_name_any_listed_type(tmp_path):
    loaded = settings(tmp_path, "[rule]\nnotify_types = ['record']\ntypes = ['actionable', 'record']")
    assert loaded.rule.default_notify_types == ("record",)


def test_rule_defaults_are_english(tmp_path):
    loaded = settings(tmp_path)
    assert loaded.rule.type_label == "Type" and "actionable" in loaded.rule.types
    assert loaded.rule.default_notify_types == ("actionable",)
    assert rule.format_problem("Designer: x\nType: record\n", loaded) is None


def test_launch_config_preserves_argv_and_defaults(tmp_path):
    assert settings(tmp_path).launch == config.Launch()
    loaded = settings(tmp_path, '[launch]\npreflight = ["python", "", "two words"]')
    assert loaded.launch.preflight == ("python", "", "two words")
    assert loaded.launch.preflight_timeout == 300
    assert loaded.launch.keep_days == 14
    assert settings(tmp_path, "[launch]\nkeep_days = 0").launch.keep_days == 0
    assert loaded.launch.require == ()
    assert settings(tmp_path, '[launch]\nrequire = ["progress", "expect_hours"]').launch.require == (
        "progress", "expect_hours")


@pytest.mark.parametrize("text", [None, CHINESE])
def test_default_designer_signature_is_shared_and_requires_separator(tmp_path, text):
    loaded = settings(tmp_path, text)
    roles = loaded.roles
    signature = roles.signature(roles.designer)
    assert loaded.designer_signatures == (signature,)
    assert rule.format_problem(f"{signature}decision\nType{roles.separator}record\n", loaded) is None
    assert watch.signer(f"## {signature}decision", loaded) == roles.designer
    for prefix in (roles.designer, roles.designer + " (other): "):
        assert rule.format_problem(f"{prefix}\nType{roles.separator}record\n", loaded) is not None
        assert watch.signer(prefix, loaded) == roles.user
    assert watch.signer(roles.verifier + " report", loaded) == roles.verifier
    assert watch.signer(roles.orchestrator + " update", loaded) == roles.orchestrator


@pytest.mark.parametrize("prefix", ["总设计：", "总设计（训练）："])
def test_rule_and_watch_share_configured_designer_signatures(tmp_path, prefix):
    loaded = settings(tmp_path, RULING + 'signatures = ["总设计：", "总设计（训练）："]\n')
    assert rule.format_problem(f"{prefix}结论\n类型：可执行\n", loaded) is None
    assert watch.signer(f"{prefix}结论", loaded) == loaded.roles.designer
    problem = rule.format_problem("其他设计：结论\n类型：可执行\n", loaded)
    assert "'总设计：'" in problem and "'总设计（训练）：'" in problem
    assert watch.signer("其他设计：结论", loaded) == loaded.roles.user


def test_explicit_signatures_replace_default_and_preserve_spaces(tmp_path):
    loaded = settings(tmp_path, '[rule]\nsignatures = ["Training designer: "]')
    assert loaded.rule.signatures == ("Training designer: ",)
    assert rule.format_problem("Training designer: decision\nType: record", loaded) is None
    assert watch.signer("Training designer: decision", loaded) == loaded.roles.designer
    for prefix in ("Training designer:", "Designer: decision"):
        assert rule.format_problem(f"{prefix}\nType: record", loaded) is not None
        assert watch.signer(prefix, loaded) == loaded.roles.user


@pytest.mark.parametrize("prefix", ["总设计：", "总设计（训练）："])
def test_rule_command_accepts_each_configured_signature(ruling, tmp_path, prefix):
    (tmp_path / config.FILE).write_text(RULING + 'signatures = ["总设计：", "总设计（训练）："]\n')
    assert ruling.run([comment_pages("用户：问"), (0, URL)], text=f"{prefix}结论\n类型：可执行\n") == 0
    assert len(ruling.calls) == 2


def test_rule_command_refuses_unlisted_signature_before_posting(ruling, tmp_path, capsys):
    (tmp_path / config.FILE).write_text(RULING + 'signatures = ["总设计：", "总设计（训练）："]\n')
    assert ruling.run([], text="总设计（其他）：结论\n类型：可执行\n") == 1
    error = capsys.readouterr().err
    assert "'总设计：'" in error and "'总设计（训练）：'" in error
    assert ruling.calls == [] and ruling.sends == []


@pytest.mark.parametrize("signature", ["  Design: ", "# Design: "])
def test_configured_signature_is_matched_before_watch_markdown_normalization(tmp_path, signature):
    loaded = settings(tmp_path, f"[rule]\nsignatures = {json.dumps([signature])}")
    body = f"{signature}decision\nType: record"
    assert rule.format_problem(body, loaded) is None
    assert watch.signer(body, loaded) == loaded.roles.designer


def test_watch_does_not_report_a_configured_designer_as_user(tmp_path, monkeypatch):
    loaded = settings(tmp_path, RULING + 'signatures = ["总设计：", "总设计（训练）："]\n')
    comments = [comment(24, "总设计（训练）：结论"), comment(25, "总设计（其他）：提问")]
    monkeypatch.setattr(watch, "gh", lambda path: comments if "/issues/comments" in path and "page=1" in path else [])
    found = watch.collect(loaded, "o/r", "2026-10-14T08:00:00Z", "2026-10-14T08:00:00Z", set(), set())
    assert len(found) == 1
    assert "#25 用户 comment" in found[0][1] and found[0][2] is True


def test_watch_reports_future_stamped_items_once_across_batches(tmp_path, monkeypatch, capsys):
    loaded = config.Config(root=tmp_path, repo="o/r")
    monkeypatch.setattr(config, "load", lambda: loaded)
    monkeypatch.setattr(watch, "stale", lambda *args: [])
    monkeypatch.setattr(watch.time, "sleep", lambda seconds: None)
    state = tmp_path / "watch.json"
    state.write_text(json.dumps({"since": "2026-10-14T08:00:00Z", "seen": [], "stale": []}))
    comments = []
    monkeypatch.setattr(watch, "gh", lambda path: comments if "/issues/comments?" in path else [])

    def batch(number):
        comments.append({**comment(number, f"User question {number}"), "created_at": "2999-01-01T00:00:00Z",
                         "updated_at": "2999-01-01T00:00:00Z"})
        assert ding.main(["watch", "--state", str(state), "--interval", "0", "--settle", "0"]) == 0
        return capsys.readouterr().out

    assert "#26 User comment" in batch(26)
    assert "#26 User comment" not in batch(27)
    third = batch(28)
    assert "#28 User comment" in third and "#26 User comment" not in third and "#27 User comment" not in third


def test_watch_reads_seen_list_from_older_state(tmp_path, monkeypatch, capsys):
    loaded = config.Config(root=tmp_path, repo="o/r")
    monkeypatch.setattr(config, "load", lambda: loaded)
    monkeypatch.setattr(watch, "stale", lambda *args: [])
    monkeypatch.setattr(watch.time, "sleep", lambda seconds: None)
    old, new = comment(26, "User question"), comment(27, "User question")
    monkeypatch.setattr(watch, "gh", lambda path: [old, new] if "/issues/comments?" in path else [])
    line = watch.collect(loaded, "o/r", "2026-10-14T08:00:00Z", "2026-10-14T08:00:00Z", set(), set())[0][1]
    state = tmp_path / "watch.json"
    state.write_text(json.dumps({"since": "2026-10-14T08:00:00Z", "seen": [line], "stale": []}))
    assert ding.main(["watch", "--state", str(state), "--interval", "0", "--settle", "0"]) == 0
    out = capsys.readouterr().out
    assert "#27 User comment" in out and "#26 User comment" not in out


@pytest.mark.parametrize("action", [None, "pr_wakes", "finished_waits", "closable_tickets",
                                    "stalled_jobs", "overrun_jobs"])
def test_watch_settles_only_without_an_actionable_item(idle_ticket, monkeypatch, capsys, action):
    loaded, clock = idle_ticket.config, idle_ticket.clock
    monkeypatch.setattr(config, "load", lambda: loaded)
    monkeypatch.setattr(watch, "stale", lambda *args: [])
    monkeypatch.setattr(watch, "stalled_wakes", lambda *args: ([], set()))
    monkeypatch.setattr(watch, "idle", lambda *args: ([], {}))
    for name in ("unanswered_design", "unrouted_waits", "missing_waiters", "unread_roles"):
        monkeypatch.setattr(watch, name, lambda *args: [])
    monkeypatch.setattr(ding, "registered_runs", lambda: [])
    marker = ("2026-10-28T12:00:00Z", "Action ready", "action-key")
    monkeypatch.setattr(watch, "pr_wakes", lambda *args: ([marker] if action == "pr_wakes" else [], {}))
    for name in ("finished_waits", "closable_tickets", "stalled_jobs", "overrun_jobs"):
        monkeypatch.setattr(watch, name, lambda *args, name=name: [marker] if action == name else [])
    reads, sleeps = [], []

    def collect(*args, **kwargs):
        reads.append((clock.moment, watch.CACHE_TTL.get()))
        return [(watch.now(), "User comment" if len(reads) == 1 else "Fresh user comment", True)]

    def sleep(seconds):
        sleeps.append(seconds)
        clock.moment += timedelta(seconds=seconds)

    monkeypatch.setattr(watch, "collect", collect)
    monkeypatch.setattr(watch.time, "sleep", sleep)
    state = loaded.root / "watch-settle.json"
    assert ding.main(["watch", "--state", str(state), "--settle", "600"]) == 0
    assert sleeps == ([600] if action is None else [])
    assert [ttl for _, ttl in reads] == [24, 0]
    assert reads[1][0] - reads[0][0] == timedelta(seconds=600 if action is None else 0)
    out = capsys.readouterr().out
    assert out.count("Fresh user comment") == 1
    assert ("Action ready" in out) is (action is not None)
    assert json.loads(state.read_text())["since"] == watch.now()


@pytest.mark.parametrize("recover", [True, False])
def test_watch_post_settle_timeout_is_retried_without_losing_batch(tmp_path, monkeypatch, capsys, recover):
    import subprocess
    loaded = config.Config(root=tmp_path, repo="o/r")
    monkeypatch.setattr(config, "load", lambda: loaded)
    monkeypatch.setattr(watch, "stale", lambda *args: [])
    monkeypatch.setattr(watch.time, "sleep", lambda seconds: None)
    pulls = []
    original_since = "2026-10-14T08:00:00Z"
    state = tmp_path / "watch.json"
    state.write_text(json.dumps({"since": original_since, "seen": [], "stale": []}))
    original = state.read_bytes()

    def gh(path):
        assert state.read_bytes() == original
        if "/issues/comments?" in path:
            return [comment(26, "User question")]
        if "/pulls?state=all" in path:  # the new-PR listing; the stalled scan lists open PRs
            pulls.append(path)
            if len(pulls) % 2 == 0 and (not recover or len(pulls) == 2):
                raise subprocess.TimeoutExpired(["gh", "api", path], 60)
        return []

    monkeypatch.setattr(watch, "gh", gh)
    result = ding.main(["watch", "--state", str(state), "--interval", "0", "--settle", "0", "--max-errors", "2"])
    assert result == (0 if recover else 2)
    captured = capsys.readouterr()
    assert "poll failed 1/2" in captured.err
    assert len(pulls) == 4
    if recover:
        assert captured.out.count("#26 User comment") == 1
        assert json.loads(state.read_text())["since"] != original_since
    else:
        assert state.read_bytes() == original
        assert "#26 User comment" not in captured.out


@pytest.fixture
def idle_ticket(tmp_path, monkeypatch):
    class Clock(datetime):
        moment = datetime(2026, 10, 28, 12, tzinfo=timezone.utc)

        @classmethod
        def now(cls, tz=None):
            return cls.moment

    monkeypatch.setattr(watch, "datetime", Clock)
    loaded = config.Config(root=tmp_path, repo="o/r")
    last = {"id": 2601, "body": executor("Status: in progress\nWaiting on: none\nKey numbers: 1\nNext: check"),
            "created_at": "2026-10-28T10:00:00Z", "updated_at": "2026-10-28T10:00:00Z",
            "html_url": "https://github.com/o/r/issues/26#issuecomment-2601"}
    issue = {"number": 26, "comments": 1, "labels": [], "updated_at": last["updated_at"]}
    state = SimpleNamespace(config=loaded, clock=Clock, last=last, issues=[issue], comments=[last],
                            board="NAME\tCWD\tSTATUS\tISSUE\tHEAD\tRUN\n【#26】worker\t/r\tidle\t#26\thead\t\n", panes="", pulls=[])
    calls = []

    def gh(path):
        calls.append(path)
        if "/issues/26/comments?" in path:
            return state.comments
        if "/issues?state=open&per_page=100" in path:
            return state.issues
        if "/pulls?state=open&sort=updated" in path:
            return state.pulls
        raise AssertionError(path)

    monkeypatch.setattr(watch, "gh", gh)
    monkeypatch.setattr(watch, "finished_waits", lambda *args: [])
    state.board_reader = watch.board_output
    state.tmux_reader = watch.tmux_panes
    monkeypatch.setattr(watch, "board_output", lambda checkout: state.board)
    monkeypatch.setattr(watch, "tmux_panes", lambda: state.panes)
    state.calls = calls
    return state


def check_idle(ticket, observed=None, reported=None, skip=None):
    return watch.idle(ticket.config, "o/r", ticket.config.root,
                      observed or {}, reported or set(), skip or set())


def test_idle_executor_wakes_after_threshold_and_reports_comment_summary(idle_ticket):
    ticket = idle_ticket
    found, observed = check_idle(ticket)
    assert found == []
    assert observed == {"26": {"comment_id": 2601, "since": "2026-10-28T12:00:00Z"}}
    ticket.clock.moment += timedelta(minutes=46)
    found, observed = check_idle(ticket, observed)
    assert len(found) == 1 and found[0][2] == 2601
    assert "#26 executor idle for 46 minutes while still in progress" in found[0][1]
    assert "no running ding run or tmux job" in found[0][1]
    assert "Status: in progress; Waiting on: none" in found[0][1]
    assert ticket.last["html_url"] in found[0][1]


@pytest.mark.parametrize("condition", ["active", "unknown", "run", "tmux", "no_session", "done", "label", "skip"])
def test_idle_wake_requires_every_condition_and_resets_observation(idle_ticket, condition):
    ticket = idle_ticket
    _, observed = check_idle(ticket)
    ticket.clock.moment += timedelta(hours=1)
    skip = set()
    if condition in {"active", "unknown"}:
        ticket.board += f"【#26】other\t/r\t{condition}\t#26\thead\t\n"
    elif condition == "run":
        ticket.board = ticket.board.replace("head\t\n", "head\trunning\n")
    elif condition == "tmux":
        ticket.panes = "ding-issue26-job|0|python\n"
    elif condition == "no_session":
        ticket.board = ticket.board.replace("#26", "#27")
    elif condition == "done":
        ticket.last["body"] = ticket.last["body"].replace("in progress", "done")
    elif condition == "label":
        ticket.issues[0]["labels"] = [{"name": "status:awaiting-user"}]
    elif condition == "skip":
        skip = {26}
    found, pending = check_idle(ticket, observed, skip=skip)
    assert found == [] and pending == {}


@pytest.mark.parametrize("minutes", [44, 45])
def test_idle_threshold_must_be_exceeded(idle_ticket, minutes):
    _, observed = check_idle(idle_ticket)
    idle_ticket.clock.moment += timedelta(minutes=minutes)
    assert check_idle(idle_ticket, observed)[0] == []


def test_idle_accepts_not_loaded_sessions_and_ignores_shell_or_dead_tmux(idle_ticket):
    ticket = idle_ticket
    ticket.board += "【#26】other\t/r\tnotLoaded\t#26\thead\t\n"
    ticket.panes = "ding-issue26-shell|0|bash\nding-issue26-done|1|python\n"
    _, observed = check_idle(ticket)
    ticket.clock.moment += timedelta(hours=1)
    assert len(check_idle(ticket, observed)[0]) == 1


def test_idle_reports_once_per_comment_and_new_comment_starts_a_new_period(idle_ticket):
    ticket = idle_ticket
    _, observed = check_idle(ticket)
    ticket.clock.moment += timedelta(hours=1)
    found, observed = check_idle(ticket, observed)
    assert len(found) == 1
    reported = {found[0][2]}
    assert check_idle(ticket, observed, reported)[0] == []
    ticket.last.update(id=2602, created_at="2026-10-28T13:00:00Z", updated_at="2026-10-28T13:00:00Z")
    found, observed = check_idle(ticket, observed, reported)
    assert found == [] and observed["26"]["comment_id"] == 2602
    ticket.clock.moment += timedelta(minutes=46)
    assert check_idle(ticket, observed, reported)[0][0][2] == 2602


def test_idle_uses_latest_executor_comment_even_after_a_user_reply(idle_ticket):
    ticket = idle_ticket
    ticket.comments.append({"id": 2602, "body": "User followup"})
    ticket.issues[0]["comments"] = 2
    _, observed = check_idle(ticket)
    ticket.clock.moment += timedelta(hours=1)
    assert check_idle(ticket, observed)[0][0][2] == 2601


def test_idle_never_ages_before_the_latest_executor_comment_update(idle_ticket):
    ticket = idle_ticket
    _, observed = check_idle(ticket)
    ticket.clock.moment += timedelta(hours=1)
    ticket.last["updated_at"] = "2026-10-28T12:50:00Z"
    assert check_idle(ticket, observed)[0] == []


def test_idle_disabled_does_not_query_github_board_or_tmux(tmp_path, monkeypatch):
    loaded = settings(tmp_path, '[watch]\nidle_minutes = 0')
    def unexpected(*args):
        pytest.fail("disabled idle check must not query")
    for name in ("gh", "board_output", "tmux_panes"):
        monkeypatch.setattr(watch, name, unexpected)
    assert watch.idle(loaded, "o/r", tmp_path, {}, set(), set()) == ([], {})


def test_watch_config_defaults_and_unknown_keys(tmp_path):
    assert settings(tmp_path).watch.idle_minutes == 45
    assert settings(tmp_path, '[watch]\nidle_minutes = 0.5').watch.idle_minutes == 0.5
    with pytest.raises(ValueError, match=r"unknown keys in \[watch\]: idle_minute"):
        settings(tmp_path, '[watch]\nidle_minute = 1')


def test_idle_observation_survives_restart_without_advancing_since(idle_ticket, monkeypatch, capsys):
    ticket = idle_ticket
    monkeypatch.setattr(config, "load", lambda: ticket.config)
    monkeypatch.setattr(watch, "stale", lambda *args: [])
    monkeypatch.setattr(watch.time, "sleep", lambda seconds: None)
    calls = []

    def collect(*args):
        calls.append(None)
        if len(calls) > 1:
            raise RuntimeError("offline")
        return []

    monkeypatch.setattr(watch, "collect", collect)
    path = ticket.config.root / "watch.json"
    arguments = ["watch", "--state", str(path), "--since", "2026-10-28T10:00:00Z",
                 "--interval", "0", "--settle", "0", "--stale-every", "0", "--max-errors", "1"]
    assert ding.main(arguments) == 2
    state = json.loads(path.read_text())
    assert state["since"] == "2026-10-28T10:00:00Z"
    assert state["idle_observed"]["26"]["since"] == "2026-10-28T12:00:00Z"
    assert state["labels_since"] == "2026-10-28T10:00:00Z"
    def resumed_collect(config, repo, since, labels_since, seen, skip, role, versions):
        assert since == labels_since == "2026-10-28T10:00:00Z"
        return []
    monkeypatch.setattr(watch, "collect", resumed_collect)
    ticket.clock.moment += timedelta(hours=1)
    assert ding.main(arguments) == 0
    state = json.loads(path.read_text())
    assert state["idle_reported"] == [2601]
    assert "labels_since" not in state
    assert state["stale"] == []
    assert capsys.readouterr().out.count("#26 executor idle") == 1
    assert check_idle(ticket, state["idle_observed"], set(state["idle_reported"]))[0] == []


@pytest.mark.parametrize("stage", ["collect", "stale", "idle"])
@pytest.mark.parametrize("recover", [True, False])
def test_watch_bounds_errors_in_every_poll_phase(tmp_path, monkeypatch, capsys, stage, recover):
    import subprocess
    loaded = config.Config(root=tmp_path, repo="o/r")
    monkeypatch.setattr(config, "load", lambda: loaded)
    monkeypatch.setattr(watch.time, "sleep", lambda seconds: None)
    item = ("2026-10-28T12:00:00Z", "#26 recovered", True)
    monkeypatch.setattr(watch, "collect", lambda *args: [item] if stage == "collect" else [])
    monkeypatch.setattr(watch, "stale", lambda *args: [])
    monkeypatch.setattr(watch, "idle", lambda *args: ([], {}))
    monkeypatch.setattr(watch, "unanswered_design", lambda *args: [])
    monkeypatch.setattr(watch, "finished_waits", lambda *args: [])
    monkeypatch.setattr(watch, "unrouted_waits", lambda *args: [])
    monkeypatch.setattr(watch, "stalled", lambda *args: [])
    attempts = []

    def fail_then_recover(*args):
        attempts.append(None)
        if len(attempts) == 1 or not recover:
            if stage == "stale":
                raise RuntimeError("gh api failed")
            raise subprocess.TimeoutExpired(["gh", "api"], 60)
        if stage == "collect":
            return [item]
        return [(item[0], item[1], 2601)] if stage == "stale" else ([(item[0], item[1], 2601)], {})

    monkeypatch.setattr(watch, stage, fail_then_recover)
    path = tmp_path / "watch.json"
    result = ding.main(["watch", "--state", str(path), "--interval", "0", "--settle", "0", "--max-errors", "2"])
    assert result == (0 if recover else 2)
    captured = capsys.readouterr()
    assert "poll failed 1/2" in captured.err
    if recover:
        assert captured.out.count("#26 recovered") == 1
        assert path.exists()
    else:
        assert len(attempts) == 2
        assert "poll failed 2/2" in captured.err
        assert not path.exists()


def test_idle_paginates_back_to_the_latest_executor_comment(idle_ticket, monkeypatch):
    ticket = idle_ticket
    ticket.issues[0]["comments"] = 101
    gh = watch.gh
    pages = []
    def comments(path):
        if "/issues/26/comments?" in path:
            pages.append(path)
            return [{"body": "User followup"}] if path.endswith("page=2") else [ticket.last]
        return gh(path)
    monkeypatch.setattr(watch, "gh", comments)
    _, observed = check_idle(ticket)
    ticket.clock.moment += timedelta(hours=1)
    assert check_idle(ticket, observed)[0][0][2] == 2601
    assert len(pages) == 4


def test_idle_wake_skips_log_issue(idle_ticket, monkeypatch, capsys):
    from dataclasses import replace
    ticket = idle_ticket
    ticket.config = replace(ticket.config, log=config.Log(issue=26))
    monkeypatch.setattr(config, "load", lambda: ticket.config)
    monkeypatch.setattr(watch.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(watch, "stale", lambda *args: [])
    calls = []
    def collect(*args):
        calls.append(None)
        if len(calls) > 1:
            return [("2026-10-28T12:00:00Z", "other event", True)]
        return []
    monkeypatch.setattr(watch, "collect", collect)
    path = ticket.config.root / "watch.json"
    assert ding.main(["watch", "--state", str(path), "--interval", "0", "--settle", "0"]) == 0
    assert json.loads(path.read_text())["idle_observed"] == {}
    assert "#26 executor idle" not in capsys.readouterr().out


def test_stale_keeps_its_existing_silence_rule_and_comment_deduplication(idle_ticket):
    ticket = idle_ticket
    ticket.clock.moment += timedelta(hours=6)
    found = watch.stale(ticket.config, "o/r", ticket.config.root, 6, set(), set())
    assert len(found) == 1 and found[0][2] == 2601
    assert "executor silent for over 6 hours" in found[0][1]
    assert watch.stale(ticket.config, "o/r", ticket.config.root, 6, {2601}, set()) == []
    ticket.panes = "ding-issue26-job|0|python\n"
    assert watch.stale(ticket.config, "o/r", ticket.config.root, 6, set(), set()) == []


def test_idle_and_stale_use_template_names_with_an_empty_issue_column(idle_ticket):
    ticket = idle_ticket
    ticket.board = "NAME\tCWD\tSTATUS\tISSUE\tHEAD\tRUN\n【#26】worker\t/r\tidle\t\thead\t\n"
    _, observed = check_idle(ticket)
    ticket.clock.moment += timedelta(hours=1)
    assert check_idle(ticket, observed)[0][0][2] == 2601
    ticket.clock.moment += timedelta(hours=5)
    ticket.board = ticket.board.replace("head\t\n", "head\trunning\n")
    assert watch.stale(ticket.config, "o/r", ticket.config.root, 6, set(), set()) == []


@pytest.mark.parametrize("code", [0, 1])
def test_watch_board_skips_lookup_and_checks_exit_code(tmp_path, monkeypatch, code):
    output = "NAME\tCWD\tSTATUS\tISSUE\tHEAD\tRUN\nworker\t/r\tidle\t\thead\t\n"
    def board(argv, **kwargs):
        assert argv[-3:] == ["board", "--no-issue-lookup", "--no-head"]
        return SimpleNamespace(returncode=code, stdout=output, stderr="board failed" if code else "")
    monkeypatch.setattr(watch.subprocess, "run", board)
    if code:
        with pytest.raises(RuntimeError, match="board failed"):
            watch.board_output(tmp_path)
    else:
        assert watch.board_output(tmp_path) == output


def test_idle_schedule_is_independent_of_hourly_stale_check(idle_ticket, monkeypatch, capsys):
    from dataclasses import replace
    ticket = idle_ticket
    ticket.config = replace(ticket.config, watch=config.Watch(idle_minutes=15))
    monkeypatch.setattr(config, "load", lambda: ticket.config)
    monkeypatch.setattr(watch, "collect", lambda *args: [])
    start = ticket.clock.moment
    monkeypatch.setattr(watch.time, "monotonic", lambda: (ticket.clock.moment - start).total_seconds())
    monkeypatch.setattr(watch.time, "sleep", lambda seconds: setattr(
        ticket.clock, "moment", ticket.clock.moment + timedelta(seconds=seconds)))
    stale_checks = []
    monkeypatch.setattr(watch, "stale", lambda *args: stale_checks.append(ticket.clock.moment) or [])
    result = ding.main(["watch", "--state", str(ticket.config.root / "watch.json"),
                        "--interval", "7200", "--stale-every", "3600", "--settle", "0"])
    assert result == 0
    assert ticket.clock.moment - start == timedelta(minutes=20)
    assert stale_checks == [start]
    assert "#26 executor idle" in capsys.readouterr().out


@pytest.mark.parametrize("template, name, repo, expected", [
    ("【#{issue}】{name}", "【#868】worker", "", 868),
    ("【#{issue}】{name}", "【#868】two\nlines", "", 868),
    ("【#{issue}】{name}", "【#0】worker", "", None),
    ("【#{issue}】{name}", "【# 】worker", "", None),
    ("【#{issue}】{name}", "Legacy worker", "", None),
    ("{repo}#{issue:04d} {name}", "o/r#0868 Plot", "o/r", 868),
    ("{repo}#{issue:04d} {name}", "other/repo#0868 Plot", "o/r", None),
    ("{{x}} {issue:^6d} :: {name}", "{x}   26   :: Plot", "", 26),
    ("{name} #{issue}", "Worker #868", "", 868),
    ("#{issue} {name} #{issue}", "#26 Worker #26", "", 26),
    ("#{issue}", "#26", "", 26),
    ("{name}", "Worker #868", "", None),
    ("{issue}{name}", "868worker", "", None),
])
def test_session_template_ticket_parsing(template, name, repo, expected):
    assert config.Sessions(name=template).issue_number(name, repo) == expected


@pytest.mark.parametrize("phase", ["stale", "idle"])
def test_board_error_is_a_failed_poll_in_both_checks(idle_ticket, monkeypatch, capsys, phase):
    ticket = idle_ticket
    ticket.clock.moment += timedelta(hours=6)
    monkeypatch.setattr(config, "load", lambda: ticket.config)
    monkeypatch.setattr(watch, "collect", lambda *args: [])
    if phase == "idle":
        monkeypatch.setattr(watch, "stale", lambda *args: [])
    monkeypatch.setattr(watch.time, "sleep", lambda seconds: None)
    def board_failure(*args):
        raise RuntimeError("ding board failed: App Server unavailable")
    monkeypatch.setattr(watch, "board_output", board_failure)
    path = ticket.config.root / "watch.json"
    assert ding.main(["watch", "--state", str(path), "--interval", "0", "--max-errors", "2"]) == 2
    assert not path.exists()
    output = capsys.readouterr()
    assert "poll failed 1/2" in output.err and "poll failed 2/2" in output.err
    assert "#26 executor" not in output.out


@pytest.mark.parametrize("minutes, every", [(3, 60), (45, 900), (120, 900)])
def test_idle_cadence_is_capped_independently_of_poll_interval(idle_ticket, monkeypatch, minutes, every):
    from dataclasses import replace
    ticket = idle_ticket
    ticket.config = replace(ticket.config, watch=config.Watch(idle_minutes=minutes))
    monkeypatch.setattr(config, "load", lambda: ticket.config)
    monkeypatch.setattr(watch, "collect", lambda *args: [])
    monkeypatch.setattr(watch, "stale", lambda *args: [])
    start = ticket.clock.moment
    monkeypatch.setattr(watch.time, "monotonic", lambda: (ticket.clock.moment - start).total_seconds())
    monkeypatch.setattr(watch.time, "sleep", lambda seconds: setattr(
        ticket.clock, "moment", ticket.clock.moment + timedelta(seconds=seconds)))
    checks = []
    def idle(*args):
        checks.append((ticket.clock.moment - start).total_seconds())
        found = [(watch.now(), "idle wake", 2601)] if len(checks) == 3 else []
        return found, {}
    monkeypatch.setattr(watch, "idle", idle)
    assert ding.main(["watch", "--state", str(ticket.config.root / "watch.json"),
                      "--interval", "7200", "--stale-every", "3600"]) == 0
    assert checks == [0, every, 2 * every]


@pytest.mark.parametrize("unmatched_status", ["idle", "active"])
def test_watch_mixed_session_names_skip_failing_repository_scan(idle_ticket, monkeypatch, capsys, unmatched_status):
    import contextlib
    import io
    import subprocess
    ticket = idle_ticket
    root = ticket.config.root
    monkeypatch.setattr(config, "load", lambda: ticket.config)
    monkeypatch.setattr(watch, "collect", lambda *args: [])
    monkeypatch.setattr(watch, "stale", lambda *args: [])
    monkeypatch.setattr(watch, "board_output", ticket.board_reader)
    monkeypatch.setattr(ding, "repository_roots", lambda: [root])
    monkeypatch.setattr(ding, "latest_runs", lambda: {})
    monkeypatch.setattr(ding, "unwrapped_tasks", lambda **kwargs: [])
    threads = [{"id": str(index), "name": name, "cwd": str(root), "status": {"type": "idle"}}
               for index, name in enumerate(["【#26】worker", "检查 gml_10 系统盘"])]
    threads[1]["status"]["type"] = unmatched_status
    @contextlib.contextmanager
    def server(path):
        yield lambda *args: {}
    monkeypatch.setattr(ding, "app_server", server)
    monkeypatch.setattr(ding, "socket_path", lambda path: "/mock.sock")
    monkeypatch.setattr(ding, "board_threads", lambda *args: threads)
    monkeypatch.setattr(ding, "read_reply", lambda *args: "")
    lookups = []
    def failing_scan():
        lookups.append(None)
        raise subprocess.TimeoutExpired(["gh", "api", "repository-wide scan"], 60)
    monkeypatch.setattr(ding, "issue_map", failing_scan)
    def board(argv, **kwargs):
        assert argv[:4] == [watch.sys.executable, "-m", "dkitchen.ding", "board"]
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = ding.main(argv[3:])
        if code == 0:
            rows = [line.split("\t") for line in stdout.getvalue().splitlines()[1:]]
            assert [row[3] for row in rows] == ["#26", ""]
        return SimpleNamespace(returncode=code, stdout=stdout.getvalue(), stderr=stderr.getvalue())
    monkeypatch.setattr(watch.subprocess, "run", board)
    path = root / "watch.json"
    path.write_text(json.dumps({"since": "2026-10-28T10:00:00Z", "seen": [], "stale": [],
                               "idle_observed": {"26": {"comment_id": 2601, "since": "2026-10-28T11:00:00Z"}}}))
    assert ding.main(["watch", "--state", str(path), "--max-errors", "1"]) == 0
    assert lookups == []
    output = capsys.readouterr()
    assert "#26 executor idle" in output.out
    assert "poll failed" not in output.err
    assert json.loads(path.read_text())["idle_reported"] == [2601]


@pytest.mark.parametrize("template", ["#{ticket} 已答复，见票 {url}", "#{ticket} {first_line} {url}"])
def test_rule_notify_preserves_the_complete_178_character_first_line(ruling, tmp_path, template):
    first = "总设计：" + "结" * 174
    assert len(first) == 178
    configured = RULING.replace('notify = "#{ticket} 已答复，见票 {url}"', f"notify = {json.dumps(template)}")
    (tmp_path / config.FILE).write_text(configured)
    assert ruling.run([comment_pages("用户：问"), (0, URL)], "--notify", "#42",
                      text=first + "  \n类型：可执行\n正文\n") == 0
    expected = template.format(ticket=42, first_line=first, url=URL)
    if "{first_line}" not in template:
        expected += "\n" + first
    assert ruling.sends == [["send", "o/r#42", "--from", "总设计", "--message", expected]]


def test_rule_first_line_is_complete_stripped_and_skips_empty_lines():
    first = "结" * 178
    assert rule.first_line("\n  \n " + first + "  \nnext") == first
    assert rule.first_line("\n \n") == ""


@pytest.mark.parametrize("mode", ["latest", "newer"])
def test_rule_long_comment_hints_add_ellipsis(ruling, capsys, mode):
    first = "结" * 178
    if mode == "latest":
        assert ruling.run([comment_pages(first + "\nnext"), (0, URL)]) == 0
    else:
        assert ruling.run([comment_pages("问", first + "\nnext")], "--reply-to", "100") == 1
    error = capsys.readouterr().err
    assert repr(first[:100] + "…") in error
    assert first not in error


@pytest.mark.parametrize("length", [0, 39, 40, 80, 100, 101, 160, 178])
def test_display_truncation_only_marks_shortened_text(length):
    from dkitchen import truncate
    text = "结" * length
    assert truncate(text, 100) == (text if length <= 100 else text[:100] + "…")


@pytest.mark.parametrize("body", ["short", "结" * 160, "结" * 178,
                                   "Status: " + "x" * 100 + "\nWaiting on: " + "y" * 100])
def test_watch_summary_marks_truncation_only_when_needed(tmp_path, body):
    full = body.replace("\n", "; ")
    expected = full[:160] + "…" if len(full) > 160 else full
    assert watch.summary(body, settings(tmp_path)) == expected


@pytest.mark.parametrize("length", [79, 80, 81])
def test_watch_pr_title_marks_truncation(tmp_path, monkeypatch, length):
    title = "题" * length
    pull = {"number": 29, "title": title, "created_at": "2026-10-29T00:00:00Z", "html_url": "https://github.com/o/r/pull/29"}
    monkeypatch.setattr(watch, "gh", lambda path: [pull] if "/pulls?" in path else [])
    result = watch.collect(settings(tmp_path), "o/r", "2026-10-28T00:00:00Z", "2026-10-28T00:00:00Z", set(), set())
    shown = title[:80] + "…" if length > 80 else title
    assert result == [(pull["created_at"], f"PR #29 opened: {shown} {pull['html_url']}", True)]


def test_diagnostic_excerpt_truncations_are_marked(tmp_path, monkeypatch):
    loaded = settings(tmp_path)
    assert repr("x" * 40 + "…") in rule.format_problem("x" * 41, loaded)
    assert repr("x" * 40 + "…") in rule.format_problem("Designer: decision\n" + "x" * 41, loaded)
    monkeypatch.setattr(watch.subprocess, "run", lambda *args, **kwargs:
                        SimpleNamespace(returncode=1, stderr="x" * 201))
    with pytest.raises(RuntimeError, match="x{200}…$"):
        watch.board_output(tmp_path)


def test_reference_display_excerpts_are_marked(tree):
    (tree / "pkg/long.py").write_text("x" * 81 + "\n")
    findings, _, _ = refs.check("`pkg/long.py:1` holds `Ledger`", refs.Source("HEAD", tree), 0)
    assert findings[0].endswith(repr("x" * 80 + "…"))
    def offline(*args):
        raise RuntimeError("x" * 121)
    github = SimpleNamespace(repo="o/r", problem=offline)
    _, notes, _ = refs.check("see #42", refs.Source("HEAD", tree), 0, github)
    assert notes == [f"line 1 ticket #42: not checked ({'x' * 120}…)"]


def test_rule_baseline_diff_marks_omitted_lines(ruling, tmp_path, capsys):
    base = tmp_path / "base.md"
    base.write_text("\n".join(f"old {index}" for index in range(10)))
    current = "\n".join(f"new {index}" for index in range(10))
    assert ruling.run([(0, current)], "--edit-body", "--base", str(base), text="new body\n") == 1
    error = capsys.readouterr().err
    assert "-old 5\n…\n" in error
    assert "-old 6" not in error


@pytest.fixture
def role_settings(tmp_path):
    return settings(tmp_path, RULING + 'signatures = ["总设计：", "总设计（训练）："]\n')


@pytest.mark.parametrize("role, waiting, signed, expected", [
    ("总设计", "总设计", True, True),
    ("总设计", "总设计（训练）", True, False),
    ("总设计（训练）", "总设计（训练）", True, True),
    ("总设计", "核查", True, False),
    ("总设计", "无", True, False),
    ("总设计", "总设计", False, False),
    ("总设计", "总设计（训练）和总设计", True, True),
    ("总设计", "总设计和总设计（训练）", True, True),
])
def test_role_collect_wakes_only_matching_executor_comments(role_settings, monkeypatch,
                                                           role, waiting, signed, expected):
    body = f"状态：进行中\n在等：{waiting}\n关键数字：1\n下一步：等"
    if signed:
        body = executor(body)
    calls = []
    def gh(path):
        calls.append(path)
        assert "/issues/comments?" in path, "role watches must not query labels, PRs or ticket lists"
        return [comment(30, body)]
    monkeypatch.setattr(watch, "gh", gh)
    result = watch.collect(role_settings, "o/r", "2026-10-14T08:00:00Z", "2026-10-14T08:00:00Z",
                           set(), set(), role=role)
    assert bool(result) is expected
    assert len(calls) == 1
    if expected:
        assert result[0][2] is True and "#30 执行者 comment" in result[0][1]


def test_role_match_uses_all_role_names_and_strips_signature_separators(role_settings):
    from dataclasses import replace
    loaded = replace(role_settings, roles=replace(role_settings.roles, verifier="总设计（审稿）"))
    for longer in ("总设计（训练）", "总设计（审稿）"):
        body = executor(f"状态：进行中\n在等：{longer}\n关键数字：1\n下一步：等")
        assert not watch.waiting_for(body, "总设计", loaded)
        assert watch.waiting_for(body, longer, loaded)
    english = config.Config(root=loaded.root, rule=config.Rule(signatures=("Design+Ops: ", "Design+Ops (training): ")))
    body = executor("Status: in progress\nWaiting on: Design+Ops (training)\nKey numbers: 1\nNext: wait")
    assert not watch.waiting_for(body, "Design+Ops", english)
    assert watch.waiting_for(body, "Design+Ops (training)", english)


@pytest.mark.parametrize("state", ["进行中", "等用户", "完成"])
def test_role_watch_matching_comment_wakes_even_on_awaiting_user_ticket(role_settings, monkeypatch, state):
    item = comment(30, executor(f"状态：{state}\n在等：总设计\n关键数字：1\n下一步：等"))
    item["issue"] = {"labels": [{"name": role_settings.labels.awaiting_user}]}
    def gh(path):
        assert "/issues/comments?" in path
        return [item]
    monkeypatch.setattr(watch, "gh", gh)
    assert watch.collect(role_settings, "o/r", "2026-10-14T08:00:00Z", "2026-10-14T08:00:00Z",
                         set(), set(), role="总设计")[0][2] is True


def test_role_watch_skips_other_triggers_and_honors_settle(role_settings, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(config, "load", lambda: role_settings)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    calls, sleeps = [], []
    items = [comment(30, executor("状态：进行中\n在等：总设计\n关键数字：1\n下一步：等")),
             comment(31, "核查：报告"), comment(32, "用户问题")]
    def gh(path):
        calls.append(path)
        assert "/issues/comments?" in path
        return items
    monkeypatch.setattr(watch, "gh", gh)
    def forbidden(*args, **kwargs):
        pytest.fail("role watch must not consult stale, idle, board or tmux")
    for name in ("stale", "idle", "board_output", "tmux_panes"):
        monkeypatch.setattr(watch, name, forbidden)
    monkeypatch.setattr(watch.time, "sleep", lambda seconds: sleeps.append(seconds))
    assert ding.main(["watch", "--for", "总设计", "--settle", "7",
                      "--since", "2026-10-14T08:00:00Z"]) == 0
    assert len(calls) == 2 and sleeps == [7]
    output = capsys.readouterr().out
    assert output.count("#30 执行者 comment") == 1
    assert "#31" not in output and "#32" not in output
    assert watch.default_state("o/r", "总设计").exists()
    assert not watch.default_state("o/r").exists()


def test_role_watch_retains_skip_issue_and_seen_filters(role_settings, monkeypatch):
    body = executor("状态：进行中\n在等：总设计\n关键数字：1\n下一步：等")
    monkeypatch.setattr(watch, "gh", lambda path: [comment(30, body)])
    args = (role_settings, "o/r", "2026-10-14T08:00:00Z", "2026-10-14T08:00:00Z")
    item = watch.collect(*args, set(), set(), role="总设计")[0]
    assert watch.collect(*args, {item[1]}, set(), role="总设计") == []
    assert watch.collect(*args, set(), {30}, role="总设计") == []


def test_role_and_orchestrator_watches_run_concurrently_with_separate_default_states(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    loaded = config.Config(root=tmp_path, repo="o/r")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    barrier = Barrier(2)
    def collect(*args, **kwargs):
        barrier.wait(timeout=5)
        return [(watch.now(), "matching comment", True)]
    monkeypatch.setattr(watch, "collect", collect)
    monkeypatch.setattr(watch, "stale", lambda *args: [])
    monkeypatch.setattr(watch, "idle", lambda *args: ([], {}))
    monkeypatch.setattr(watch, "unanswered_design", lambda *args: [])
    monkeypatch.setattr(watch, "unrouted_waits", lambda *args: [])
    monkeypatch.setattr(watch, "stalled", lambda *args: [])
    monkeypatch.setattr(watch, "finished_waits", lambda *args: [])
    monkeypatch.setattr(watch.time, "sleep", lambda seconds: None)
    def run(role):
        args = SimpleNamespace(state=None, checkout=None, since=None, skip_issue=[], role=role,
                               interval=90, settle=0, stale_hours=6, stale_every=3600, max_errors=2,
                               stalled_hours=48)
        return watch.watch(args, loaded)
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(run, [None, "Designer"])) == [0, 0]
    default, designer = watch.default_state("o/r"), watch.default_state("o/r", "Designer")
    assert default != designer
    assert default.exists() and designer.exists()
    assert default.with_suffix(".lock") != designer.with_suffix(".lock")


def test_role_default_state_name_stays_inside_watch_directory(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    path = watch.default_state("o/r", "../../Designer/训练")
    assert path.parent == tmp_path / "ding/watch"
    assert path != watch.default_state("o/r")
    assert watch.default_state("o/r", "Designer A") != watch.default_state("o/r", "Designer/A")


def test_role_watch_explicit_state_keeps_the_existing_lock(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "load", lambda: config.Config(root=tmp_path, repo="o/r"))
    state = tmp_path / "shared.json"
    with state.with_suffix(".lock").open("w") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert ding.main(["watch", "--for", "Designer", "--state", str(state)]) == 3
    assert not state.exists()


@pytest.mark.parametrize("arguments", [["--for"], ["--for", ""], ["--for", "   "]])
def test_role_watch_requires_a_nonempty_name(arguments):
    with pytest.raises(SystemExit) as error:
        ding.main(["watch", *arguments])
    assert error.value.code == 2


def test_role_watch_retries_post_settle_timeout_without_duplicate_output(role_settings, monkeypatch, tmp_path, capsys):
    import subprocess
    monkeypatch.setattr(config, "load", lambda: role_settings)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(watch.time, "sleep", lambda seconds: None)
    calls = []
    def gh(path):
        assert "/issues/comments?" in path
        calls.append(path)
        if len(calls) == 2:
            raise subprocess.TimeoutExpired(["gh", "api", path], 60)
        return [comment(30, executor("状态：进行中\n在等：总设计\n关键数字：1\n下一步：等"))]
    monkeypatch.setattr(watch, "gh", gh)
    assert ding.main(["watch", "--for", "总设计", "--since", "2026-10-14T08:00:00Z",
                      "--interval", "0", "--settle", "0", "--max-errors", "2"]) == 0
    output = capsys.readouterr()
    assert len(calls) == 4
    assert "poll failed 1/2" in output.err
    assert output.out.count("#30 执行者 comment") == 1


@pytest.mark.parametrize("prefix", ["核查：", "总设计：", "总编排：", "用户："])
def test_role_watch_ignores_non_executor_roles_even_when_waiting_on_target(role_settings, monkeypatch, prefix):
    body = prefix + "报告\n在等：总设计\n关键数字：1\n下一步：等"
    monkeypatch.setattr(watch, "gh", lambda path: [comment(30, body)])
    assert watch.collect(role_settings, "o/r", "2026-10-14T08:00:00Z", "2026-10-14T08:00:00Z",
                         set(), set(), role="总设计") == []


@pytest.fixture
def routed_settings(tmp_path):
    return settings(tmp_path, RULING.replace('[status]\n', '[status]\npaused = "暂停"\n') + '''
signatures = ["总设计：", "总设计（训练）："]
[roles.aliases]
"总设计（训练）" = ["训练设计"]
[watch]
handoff = ["交"]
''')


@pytest.mark.parametrize("body, training, general", [
    (executor("状态: 进行中\n在等: 核查和训练设计裁定…\n关键数字: 1\n下一步: 等"), True, False),
    (executor("状态: 进行中\n在等: 总设计(训练)\n关键数字: 1\n下一步: 等"), True, False),
    (executor("状态: 暂停\n在等: 用户/训练设计重新排期\n关键数字: 1\n下一步: 交总设计"), False, False),
    (executor("状态: 等设计\n在等: 裁定 X\n关键数字: 1\n下一步: 等"), False, True),
    (executor("状态: 进行中\n在等: 无\n关键数字: 1\n下一步: 交总设计决定"), False, True),
    ("核查：结论\n交总设计决定", False, True),
    ("总编排：请求\n@总设计 请裁定", False, True),
    ("用户请求\n总设计：请裁定", False, True),
    ("用户请求\n@训练设计 请裁定", True, False),
    ("总设计：自己的裁定\n交总设计", False, False),
    ("总设计(训练):自己的裁定\n@训练设计", False, False),
])
def test_issue32_mention_replays(routed_settings, body, training, general):
    assert watch.role_wakes(body, "总设计（训练）", routed_settings) is training
    assert watch.role_wakes(body, "总设计", routed_settings) is general


@pytest.fixture
def owner_settings(tmp_path):
    return settings(tmp_path, RULING.replace('[status]\n', '[status]\npaused = "暂停"\n') + '''
signatures = ["总设计：", "总设计（训练）：", "总工程师："]
[roles.aliases]
"总设计（训练）" = ["训练设计"]
[watch]
handoff = ["交"]
design_line = "设计："
''')


DESIGNERS = ("总设计", "总设计（训练）", "总工程师")


@pytest.mark.parametrize("waiting, ticket, woken", [
    ("总编排", "母票：#2118\n设计：训练设计；PR 由核查审", "总编排"),
    ("核查", "", "核查"),
    ("", "母票：#2118\n设计：训练设计；PR 由核查审\n相关：#2119", "总设计（训练）"),
    ("无", "设计: 总工程师", "总工程师"),
    ("", "", "总设计"),
    ("裁定 X", "设计：外部团队", "总设计"),
])
def test_waiting_on_design_fallback_follows_named_role_then_ticket_owner(owner_settings, waiting, ticket, woken):
    body = executor(f"状态: 等设计\n在等: {waiting}\n关键数字: 1\n下一步: 等")
    reads = []
    def read():
        reads.append(1)
        return ticket
    for role in (*DESIGNERS, "总编排", "核查"):
        assert watch.role_wakes(body, role, owner_settings, read) is (role == woken), role
    assert watch.design_request(body, owner_settings, ticket) == ([woken] if woken in DESIGNERS else [])
    if woken not in DESIGNERS:
        assert reads == []


def test_role_watch_reads_ticket_body_once_per_poll_for_the_fallback(owner_settings, monkeypatch):
    body = executor("状态: 等设计\n在等: \n关键数字: 1\n下一步: 等")
    calls = []
    def gh(path):
        calls.append(path)
        if path == "repos/o/r/issues/30":
            return {"body": "设计：训练设计"}
        return [comment(30, body)] if "/comments?" in path else []
    monkeypatch.setattr(watch, "gh", gh)
    token = watch.RECENT.set({})
    try:
        for role, wakes in (("总设计（训练）", True), ("训练设计", True), ("总设计", False)):
            found = watch.collect(owner_settings, "o/r", "2026-10-14T08:00:00Z", "2026-10-14T08:00:00Z",
                                  set(), set(), role=role)
            assert bool(found) is wakes
    finally:
        watch.RECENT.reset(token)
    assert calls.count("repos/o/r/issues/30") == 1


def test_design_line_must_be_one_nonempty_line(tmp_path):
    with pytest.raises(ValueError, match=r"\[watch\] design_line must be one nonempty line"):
        settings(tmp_path, '[watch]\ndesign_line = "  "\n')


def test_alias_matching_is_shared_with_orchestrator_and_normalizes_width(routed_settings):
    body = executor("状态: 进行中\n在等: 训练设计师\n关键数字: 1\n下一步: 等")
    assert watch.waiting_for(body, "总设计（训练）", routed_settings)
    assert watch.waiting_for(body, "训练设计", routed_settings)
    assert not watch.waiting_for(body, "总设计", routed_settings)
    assert watch.executor_wakes(body, False, routed_settings)
    paused = body.replace("进行中", "暂停")
    assert watch.executor_wakes(paused, False, routed_settings)  # Same waiting-name test as in progress.
    assert not watch.executor_wakes(executor("状态: 暂停\n在等: 无"), False, routed_settings)


@pytest.mark.parametrize("kind", ["idle", "stale"])
@pytest.mark.parametrize("after", [False, True])
def test_status_label_only_suppresses_when_added_after_executor(idle_ticket, monkeypatch, kind, after):
    ticket = idle_ticket
    ticket.issues[0]["labels"] = [{"name": "status:blocked"}]
    original = watch.gh
    def gh(path):
        if "/events?" in path:
            return [{"event": "labeled", "label": {"name": "status:blocked"},
                     "created_at": "2026-10-28T11:00:00Z" if after else "2026-10-28T09:00:00Z"}]
        return original(path)
    monkeypatch.setattr(watch, "gh", gh)
    if kind == "idle":
        _, observed = check_idle(ticket)
        ticket.clock.moment += timedelta(hours=1)
        result, _ = check_idle(ticket, observed)
    else:
        ticket.clock.moment += timedelta(hours=6)
        result = watch.stale(ticket.config, "o/r", ticket.config.root, 6, set(), set())
    assert bool(result) is not after


@pytest.fixture
def unanswered_ticket(idle_ticket, routed_settings):
    ticket = idle_ticket
    ticket.config = routed_settings
    ticket.last.update(created_at="2026-10-28T11:29:00Z", updated_at="2026-10-28T11:29:00Z",
                       body=executor("状态: 等设计\n在等: 裁定 X\n关键数字: 1\n下一步: 等"))
    return ticket


@pytest.fixture
def verifier_wait(idle_ticket, routed_settings, monkeypatch):
    ticket = idle_ticket
    ticket.config = routed_settings
    ticket.last.update(created_at="2026-10-28T11:15:00Z", updated_at="2026-10-28T11:15:00Z",
                       body=executor("状态: 进行中\n在等: 核查\n关键数字: 1\n下一步: 等"))
    monkeypatch.setattr(config, "load", lambda: ticket.config)
    return ticket


def test_waits_lists_verifier_wait_until_verifier_replies(verifier_wait, capsys):
    ticket = verifier_wait
    assert ding.main(["waits"]) == 0
    output = capsys.readouterr().out
    assert "#26 waiting on 核查 for 45 minutes" in output
    assert "状态: 进行中; 在等: 核查" in output and ticket.last["html_url"] in output
    ticket.comments.append({"id": 2602, "body": "核查：已核对"})
    ticket.issues[0]["comments"] = 2
    assert ding.main(["waits", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == []


@pytest.mark.parametrize("latest", ["状态: 进行中\n在等: 无", "状态: 暂停\n在等: 核查"])
def test_waits_ignores_superseded_and_paused_waits(verifier_wait, capsys, latest):
    ticket = verifier_wait
    ticket.comments.append({**ticket.last, "id": 2602, "body": executor(latest), "created_at": "2026-10-28T11:20:00Z"})
    ticket.issues[0]["comments"] = 2
    assert ding.main(["waits"]) == 0
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("requested, reply", [
    ("总编排", "总编排：已安排"), ("用户", "同意"), ("训练设计", "总设计(训练): 已答复"),
])
def test_waits_requires_a_reply_from_the_requested_role(verifier_wait, capsys, requested, reply):
    ticket = verifier_wait
    ticket.last["body"] = executor(f"状态: 进行中\n在等: {requested}\n关键数字: 1\n下一步: 等")
    ticket.comments.append({"id": 2602, "body": "核查：其他工作已核对"})
    ticket.issues[0]["comments"] = 2
    assert ding.main(["waits", "--json"]) == 0
    assert len(json.loads(capsys.readouterr().out)) == 1
    ticket.comments.append({"id": 2603, "body": reply})
    ticket.issues[0]["comments"] = 3
    assert ding.main(["waits", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == []


@pytest.mark.parametrize("target, matches", [("总设计（训练）", True), ("总设计(训练)", True), ("训练设计", True), ("总设计", False)])
def test_waits_for_uses_aliases_width_and_longest_name(verifier_wait, capsys, target, matches):
    ticket = verifier_wait
    ticket.last["body"] = executor("状态：进行中\n在等：训练设计师\n关键数字：1\n下一步：等")
    ticket.comments.append({"id": 2602, "body": "总设计：另一个岗位的答复"})
    ticket.issues[0]["comments"] = 2
    assert ding.main(["waits", "--for", target, "--json"]) == 0
    found = json.loads(capsys.readouterr().out)
    assert bool(found) is matches
    if matches:
        assert found[0]["role"] == "总设计（训练）" and found[0]["minutes"] == 45


def test_waits_reports_unanswered_targets_independently(verifier_wait, capsys):
    ticket = verifier_wait
    ticket.last["body"] = executor("状态: 进行中\n在等: 核查、总设计\n关键数字: 1\n下一步: 等")
    ticket.comments.append({"id": 2602, "body": "核查：答复"})
    ticket.issues[0]["comments"] = 2
    assert ding.main(["waits", "--json"]) == 0
    assert [item["role"] for item in json.loads(capsys.readouterr().out)] == ["总设计"]


def test_designer_reply_does_not_hide_an_older_verifier_wait(verifier_wait, monkeypatch):
    ticket = verifier_wait
    ticket.issues[0]["comments"] = 201
    original = watch.gh
    pages = []
    def gh(path):
        if "/comments?" in path:
            pages.append(path)
            if path.endswith("page=3"):
                return [{"id": 2602, "body": "总设计：其他工作已答复"}]
            assert path.endswith("page=2")
            return [ticket.last]
        return original(path)
    monkeypatch.setattr(watch, "gh", gh)
    found = watch.unanswered_design(ticket.config, "o/r", set(), set())
    assert len(found) == 1 and "waiting on 核查 for 45 minutes" in found[0][1]
    assert len(pages) == 2


def test_waits_default_zero_lists_waits_without_enabling_backstop(verifier_wait, capsys):
    from dataclasses import replace
    ticket = verifier_wait
    ticket.config = replace(ticket.config, watch=config.Watch(design_answer_minutes=0))
    assert ding.main(["waits", "--json"]) == 0
    assert len(json.loads(capsys.readouterr().out)) == 1
    assert watch.unanswered_design(ticket.config, "o/r", set(), set()) == []


def test_waits_query_failure_is_not_an_empty_success(verifier_wait, monkeypatch, capsys):
    def failed(path):
        raise RuntimeError("GitHub unavailable")
    monkeypatch.setattr(watch, "gh", failed)
    assert ding.main(["waits", "--json"]) == 1
    output = capsys.readouterr()
    assert output.out == "" and "GitHub unavailable" in output.err


def test_waits_sorts_oldest_first_and_ignores_prs(verifier_wait, monkeypatch, capsys):
    ticket = verifier_wait
    older = {**ticket.last, "id": 2701, "created_at": "2026-10-28T11:00:00Z", "html_url": "https://github.com/o/r/issues/27#issuecomment-2701"}
    ticket.issues += [{"number": 27, "comments": 1, "labels": [], "updated_at": older["created_at"]},
                      {"number": 28, "comments": 1, "pull_request": {}}]
    original = watch.gh
    monkeypatch.setattr(watch, "gh", lambda path: [older] if "/issues/27/comments?" in path else original(path))
    assert ding.main(["waits", "--json"]) == 0
    found = json.loads(capsys.readouterr().out)
    assert [item["ticket"] for item in found] == [27, 26]
    assert found[0] == {"ticket": 27, "role": "核查", "station": "核查", "minutes": 60, "summary": "状态: 进行中; 在等: 核查",
                        "url": older["html_url"], "comment_id": 2701, "created_at": older["created_at"]}


@pytest.mark.parametrize("minutes, count", [(None, 1), ("45", 0), ("46", 0), ("0", 1)])
def test_waits_threshold_and_default(verifier_wait, capsys, minutes, count):
    options = ["--minutes", minutes] if minutes is not None else []
    assert ding.main(["waits", "--json", *options]) == 0
    assert len(json.loads(capsys.readouterr().out)) == count


@pytest.mark.parametrize("options", [["--minutes", "-1"], ["--minutes", "nan"], ["--minutes", "inf"], ["--for", " "]])
def test_waits_rejects_invalid_options(capsys, options):
    with pytest.raises(SystemExit) as error:
        ding.main(["waits", *options])
    assert error.value.code == 2


@pytest.mark.parametrize("sink, exists", [("null", False), ("null", True), ("pipe", False), ("file", False)])
def test_watch_refuses_null_stdout_before_polling_or_touching_state(tmp_path, sink, exists):
    import subprocess
    import sys
    path = tmp_path / "state" / "watch.json"
    initial = '{"since": "2026-10-28T10:00:00Z", "seen": [], "stale": []}'
    if exists:
        path.parent.mkdir()
        path.write_text(initial)
    script = '''
from pathlib import Path
import sys
from dkitchen import config, ding, watch
config.load = lambda: config.Config(root=Path.cwd(), repo="o/r")
def collect(*args, **kwargs):
    Path("polled").write_text("yes")
    return [(watch.now(), "fixture wait", True)]
watch.collect = collect
watch.idle = lambda *args: ([], {})
watch.stale = watch.unanswered_design = watch.unrouted_waits = watch.stalled = watch.finished_waits = lambda *args: []
sys.exit(ding.main(["watch", "--state", sys.argv[1], "--settle", "0"]))
'''
    output_path = tmp_path / "output.txt"
    if sink == "pipe":
        result = subprocess.run([sys.executable, "-c", script, str(path)], cwd=tmp_path, capture_output=True, text=True, timeout=10)
        output = result.stdout
    else:
        with (Path("/dev/null") if sink == "null" else output_path).open("w") as destination:
            result = subprocess.run([sys.executable, "-c", script, str(path)], cwd=tmp_path, stdout=destination,
                                    stderr=subprocess.PIPE, text=True, timeout=10)
        output = output_path.read_text() if sink == "file" else ""
    if sink == "null":
        assert result.returncode == 3 and "stdout is /dev/null" in result.stderr
        assert not (tmp_path / "polled").exists() and not path.with_suffix(".lock").exists()
        if exists:
            assert path.read_text() == initial
        else:
            assert not path.parent.exists()
    else:
        assert result.returncode == 0 and "fixture wait" in output
        assert path.exists() and (tmp_path / "polled").exists()


def test_unanswered_design_reports_default_and_alias_targets_once(unanswered_ticket):
    ticket = unanswered_ticket
    found = watch.unanswered_design(ticket.config, "o/r", set(), set())
    assert len(found) == 1 and found[0][2] == 2601
    assert "waiting on 总设计 for 31 minutes with no designer reply" in found[0][1]
    assert watch.unanswered_design(ticket.config, "o/r", {2601}, set()) == []
    ticket.last["body"] = executor("状态: 进行中\n在等: 训练设计\n关键数字: 1\n下一步: 等")
    found = watch.unanswered_design(ticket.config, "o/r", set(), set())
    assert "waiting on 总设计（训练）" in found[0][1]


@pytest.mark.parametrize("reply", ["总设计：答复", "总设计（训练）：答复", "总设计(训练):答复", "训练设计：答复"])
def test_designer_reply_prevents_backstop(unanswered_ticket, reply):
    ticket = unanswered_ticket
    ticket.comments.append({"id": 2602, "body": reply, "created_at": "2026-10-28T11:40:00Z"})
    ticket.issues[0]["comments"] = 2
    assert watch.unanswered_design(ticket.config, "o/r", set(), set()) == []


def test_unanswered_design_does_not_report_paused_or_premature_request(unanswered_ticket):
    ticket = unanswered_ticket
    ticket.last["created_at"] = "2026-10-28T11:30:00Z"
    assert watch.unanswered_design(ticket.config, "o/r", set(), set()) == []
    ticket.last.update(created_at="2026-10-28T11:00:00Z", body=executor("状态: 暂停\n在等: 训练设计"))
    assert watch.unanswered_design(ticket.config, "o/r", set(), set()) == []


@pytest.mark.parametrize("body, created_at, reported, expected", [
    ("状态: 进行中\n在等: 无", "2026-10-28T11:29:00Z", set(), []),
    ("状态: 暂停\n在等: 训练设计", "2026-10-28T11:29:00Z", set(), []),
    ("状态: 等设计\n在等: 裁定 X", "2026-10-28T11:40:00Z", set(), []),
    ("状态: 等设计\n在等: 裁定 X", "2026-10-28T11:29:00Z", {2602}, []),
    ("状态: 等设计\n在等: 裁定 X", "2026-10-28T11:29:00Z", set(), [2602]),
])
def test_backstop_only_considers_latest_executor_comment(unanswered_ticket, body, created_at, reported, expected):
    ticket = unanswered_ticket
    ticket.last["created_at"] = "2026-10-28T11:00:00Z"
    ticket.comments.append({**ticket.last, "id": 2602, "body": executor(body), "created_at": created_at})
    ticket.issues[0]["comments"] = 2
    found = watch.unanswered_design(ticket.config, "o/r", reported, set())
    assert [item[2] for item in found] == expected


def test_verifier_handoff_wakes_role_but_remains_reference_for_orchestrator(routed_settings, monkeypatch):
    item = comment(32, "核查：结论\n交总设计决定")
    def gh(path):
        return [item] if "/issues/comments?" in path else []
    monkeypatch.setattr(watch, "gh", gh)
    args = (routed_settings, "o/r", "2026-10-14T08:00:00Z", "2026-10-14T08:00:00Z", set(), set())
    role = watch.collect(*args, role="总设计")
    orchestrator = watch.collect(*args)
    assert role[0][2] is True and "for reference" not in role[0][1]
    assert orchestrator[0][2] is False and "for reference" in orchestrator[0][1]


@pytest.mark.parametrize("target", [None, "核查"])
def test_backstop_persists_ids_and_does_not_repeat_after_restart(unanswered_ticket, monkeypatch, capsys, target):
    ticket = unanswered_ticket
    if target:
        ticket.last["body"] = executor(f"状态: 进行中\n在等: {target}\n关键数字: 1\n下一步: 等")
    monkeypatch.setattr(config, "load", lambda: ticket.config)
    monkeypatch.setattr(watch, "collect", lambda *args: [])
    monkeypatch.setattr(watch, "stale", lambda *args: [])
    monkeypatch.setattr(watch, "idle", lambda *args: ([], {}))
    monkeypatch.setattr(watch.time, "sleep", lambda seconds: None)
    path = ticket.config.root / "backstop.json"
    args = ["watch", "--state", str(path), "--since", "2026-10-28T10:00:00Z", "--settle", "0"]
    assert ding.main(args) == 0
    assert json.loads(path.read_text())["design_reported"] == [2601]
    monkeypatch.setattr(watch, "collect", lambda *args: [(watch.now(), "other activity", True)])
    assert ding.main(args) == 0
    output = capsys.readouterr().out
    assert output.count("no role reply" if target else "no designer reply") == 1
    assert "other activity" in output


def test_backstop_runs_on_idle_cadence_instead_of_each_poll(unanswered_ticket, monkeypatch):
    ticket = unanswered_ticket
    ticket.last["created_at"] = "2026-10-28T12:00:00Z"
    monkeypatch.setattr(config, "load", lambda: ticket.config)
    monkeypatch.setattr(watch, "collect", lambda *args: [])
    monkeypatch.setattr(watch, "stale", lambda *args: [])
    monkeypatch.setattr(watch, "idle", lambda *args: ([], {}))
    start = ticket.clock.moment
    monkeypatch.setattr(watch.time, "monotonic", lambda: (ticket.clock.moment - start).total_seconds())
    monkeypatch.setattr(watch.time, "sleep", lambda seconds: setattr(
        ticket.clock, "moment", ticket.clock.moment + timedelta(seconds=seconds)))
    check = watch.unanswered_design
    checks = []
    def traced(*args):
        checks.append((ticket.clock.moment - start).total_seconds())
        return check(*args)
    monkeypatch.setattr(watch, "unanswered_design", traced)
    assert ding.main(["watch", "--state", str(ticket.config.root / "cadence.json"),
                      "--interval", "60", "--settle", "0"]) == 0
    assert checks == [0, 900, 1800, 2700]


def test_for_watch_never_runs_design_backstop(routed_settings, monkeypatch, tmp_path):
    monkeypatch.setattr(config, "load", lambda: routed_settings)
    monkeypatch.setattr(watch, "gh", lambda path: [comment(32, executor("状态: 进行中\n在等: 训练设计"))])
    def forbidden(*args):
        pytest.fail("--for must not consult periodic checks")
    for name in ("unanswered_design", "finished_waits", "idle", "stale", "board_output", "tmux_panes"):
        monkeypatch.setattr(watch, name, forbidden)
    monkeypatch.setattr(watch.time, "sleep", lambda seconds: None)
    assert ding.main(["watch", "--for", "总设计（训练）", "--state", str(tmp_path / "role.json"),
                      "--since", "2026-10-14T08:00:00Z", "--settle", "0"]) == 0


def test_backstop_can_be_disabled_and_does_not_depend_on_idle_enabled(unanswered_ticket, monkeypatch):
    from dataclasses import replace
    ticket = unanswered_ticket
    disabled = replace(ticket.config, watch=config.Watch(design_answer_minutes=0))
    original = watch.gh
    def forbidden(*args):
        pytest.fail("disabled backstop must not query GitHub")
    monkeypatch.setattr(watch, "gh", forbidden)
    assert watch.unanswered_design(disabled, "o/r", set(), set()) == []
    monkeypatch.setattr(watch, "gh", original)
    ticket.config = replace(ticket.config, watch=config.Watch(idle_minutes=0))
    monkeypatch.setattr(config, "load", lambda: ticket.config)
    monkeypatch.setattr(watch, "collect", lambda *args: [])
    monkeypatch.setattr(watch, "stale", lambda *args: [])
    assert ding.main(["watch", "--state", str(ticket.config.root / "idle-off.json")]) == 0


def test_backstop_reads_only_latest_page_when_all_watched_roles_replied(unanswered_ticket, monkeypatch):
    ticket = unanswered_ticket
    ticket.issues[0]["comments"] = 202
    original = watch.gh
    pages = []
    def gh(path):
        if "/comments?" in path:
            pages.append(path)
            assert path.endswith("page=3")
            return [{"id": 2602, "body": "总设计：已答复"}, {"id": 2603, "body": "核查：已答复"}]
        return original(path)
    monkeypatch.setattr(watch, "gh", gh)
    assert watch.unanswered_design(ticket.config, "o/r", set(), set()) == []
    assert len(pages) == 1


@pytest.mark.parametrize("phase", ["idle", "stale"])
def test_label_history_failure_retries_without_advancing_state(idle_ticket, monkeypatch, phase):
    import subprocess
    ticket = idle_ticket
    ticket.clock.moment += timedelta(hours=6)
    ticket.issues[0]["labels"] = [{"name": "status:blocked"}]
    monkeypatch.setattr(config, "load", lambda: ticket.config)
    monkeypatch.setattr(watch, "collect", lambda *args: [])
    if phase == "idle":
        monkeypatch.setattr(watch, "stale", lambda *args: [])
    original = watch.gh
    def gh(path):
        if "/events?" in path:
            raise subprocess.TimeoutExpired(["gh", "api", path], 60)
        return original(path)
    monkeypatch.setattr(watch, "gh", gh)
    monkeypatch.setattr(watch.time, "sleep", lambda seconds: None)
    path = ticket.config.root / "errors.json"
    assert ding.main(["watch", "--state", str(path), "--max-errors", "2", "--interval", "0"]) == 2
    assert not path.exists()


def test_backstop_api_failure_uses_bounded_retry_and_preserves_state(unanswered_ticket, monkeypatch):
    import subprocess
    ticket = unanswered_ticket
    monkeypatch.setattr(config, "load", lambda: ticket.config)
    monkeypatch.setattr(watch, "collect", lambda *args: [])
    monkeypatch.setattr(watch, "stale", lambda *args: [])
    monkeypatch.setattr(watch, "idle", lambda *args: ([], {}))
    original = watch.gh
    def gh(path):
        if "/comments?" in path:
            raise subprocess.TimeoutExpired(["gh", "api", path], 60)
        return original(path)
    monkeypatch.setattr(watch, "gh", gh)
    monkeypatch.setattr(watch.time, "sleep", lambda seconds: None)
    path = ticket.config.root / "backstop-errors.json"
    initial = json.dumps({"since": "2026-10-28T10:00:00Z", "seen": [], "stale": [], "design_reported": []})
    path.write_text(initial)
    assert ding.main(["watch", "--state", str(path), "--max-errors", "2", "--interval", "0"]) == 2
    assert path.read_text() == initial


def test_open_issue_pagination_reaches_older_tickets_without_duplicates(monkeypatch):
    paths = []
    def gh(path):
        paths.append(path)
        return [{"number": number} for number in range(1, 101)] if path.endswith("page=1") else [{"number": 100}, {"number": 318}]
    monkeypatch.setattr(watch, "gh", gh)
    assert [issue["number"] for issue in watch.open_issues("o/r")] == [*range(1, 101), 318]
    assert len(paths) == 2


def test_optional_config_defaults_are_backward_compatible(tmp_path):
    loaded = settings(tmp_path)
    assert loaded.roles.aliases == {}
    assert loaded.status.paused is None
    assert loaded.watch.design_answer_minutes == 30
    assert settings(tmp_path, '[watch]\ndesign_answer_minutes = 0').watch.design_answer_minutes == 0


def test_backstop_reports_new_requests_after_a_previous_designer_reply(unanswered_ticket):
    ticket = unanswered_ticket
    older_reply = {"id": 2600, "body": "总设计：之前已答复", "created_at": "2026-10-28T11:00:00Z"}
    ticket.comments.insert(0, older_reply)
    ticket.issues[0]["comments"] = 2
    assert watch.unanswered_design(ticket.config, "o/r", set(), set())[0][2] == 2601
    assert watch.unanswered_design(ticket.config, "o/r", set(), {26}) == []


def test_label_history_uses_latest_addition_and_requires_a_newer_event(idle_ticket, monkeypatch):
    ticket = idle_ticket
    issue = ticket.issues[0]
    issue["labels"] = [{"name": "status:blocked"}]
    events = [{"event": "labeled", "label": {"name": "status:blocked"}, "created_at": "2026-10-28T09:00:00Z"},
              {"event": "unlabeled", "label": {"name": "status:blocked"}, "created_at": "2026-10-28T09:30:00Z"},
              {"event": "labeled", "label": {"name": "status:blocked"}, "created_at": "2026-10-28T11:00:00Z"}]
    monkeypatch.setattr(watch, "gh", lambda path: events)
    assert watch.label_suppresses(ticket.config, "o/r", issue, ticket.last)
    events.clear()
    assert not watch.label_suppresses(ticket.config, "o/r", issue, ticket.last)


@pytest.mark.parametrize('verdict, expected', [('pass', 'success'), ('changes', 'failure')])
def test_review_posts_comment_and_status_on_full_head(tmp_path, monkeypatch, capsys, verdict, expected):
    loaded = settings(tmp_path, 'repo="o/r"\n[merge]\nreview_check="review"')
    monkeypatch.setattr(config, 'load', lambda: loaded)
    body = tmp_path / 'review.md'
    body.write_text('Reviewed tests.')
    calls = []
    sha = 'abcdef0123456789'
    monkeypatch.setattr(orchestrate, 'call', fake_call([
        (0, json.dumps({'headRefOid': sha})), (0, '{"html_url":"https://review"}'), (0, '{}')], calls))
    assert ding.main(['review', '7', sha[:8], verdict, '--body-file', str(body)]) == 0
    line = 'pass' if verdict == 'pass' else 'changes requested, see below'
    assert calls[1][-1].startswith(f'body=Reviewed {sha[:8]}: {line}\n\n') and 'Reviewed tests.' in calls[1][-1]
    assert calls[2] == ('gh', 'api', f'repos/o/r/statuses/{sha}', '-f', f'state={expected}',
                        '-f', 'context=review', '-f', 'target_url=https://review')


@pytest.mark.parametrize('stage, message, count', [('head', 'HEAD is now', 1),
    ('comment', 'review comment failed', 2), ('status', 'review status failed', 3)])
def test_review_refuses_stale_sha_and_reports_partial_failure(tmp_path, monkeypatch, capsys, stage, message, count):
    loaded = settings(tmp_path, 'repo="o/r"\n[merge]\nreview_check="review"')
    body = tmp_path / 'review.md'
    body.write_text('details')
    calls = []
    responses = [(0, '{"headRefOid":"abc123"}'),
                 (1, '') if stage == 'comment' else (0, '{"html_url":"https://review"}'), (1, '')]
    monkeypatch.setattr(orchestrate, 'call', fake_call(responses, calls))
    assert orchestrate.review(SimpleNamespace(pr=7, sha='old' if stage == 'head' else 'abc',
                                             verdict='pass', body_file=body), loaded) == 1
    assert message in capsys.readouterr().err
    assert len(calls) == count


@pytest.mark.parametrize('change, state, missing, reason', [
    ({'isDraft': True}, 'success', False, 'draft'),
    ({'state': 'CLOSED'}, 'success', False, 'CLOSED'),
    ({'baseRefName': 'stacked'}, 'success', False, 'stacked, not repository default branch main'),
    ({}, 'failure', False, 'failure'), ({}, 'pending', False, 'pending'),
    ({}, 'success', True, 'missing'), ({}, 'success', False, ''),
])
def test_shared_readiness_reasons(tmp_path, monkeypatch, change, state, missing, reason):
    loaded = settings(tmp_path, 'repo="o/r"\n[merge]\nreview_check="review"')
    pr = json.loads(view()[1]) | change
    monkeypatch.setattr(orchestrate, 'call', fake_call(check_responses(
        statuses=[] if missing else [commit_status(state, 'review')]), []))
    result = orchestrate.readiness(loaded, 'o/r', pr, 'main')
    assert result['ready'] == (not reason)
    assert reason in '; '.join(result['reasons'])


@pytest.mark.parametrize('ticket_body', ['', 'Claude session: worker'])
@pytest.mark.parametrize('head', ['abc123', 'new123'])
def test_review_gate_needs_no_executor_comment_and_expires_on_push(tmp_path, monkeypatch, capsys, ticket_body, head):
    loaded = settings(tmp_path, 'repo="o/r"\n[merge]\nreview_check="review"')
    calls = []
    responses = [view(head=head, body=ticket_body)] + check_responses(
        statuses=[commit_status('success', 'review')], sha='abc123')
    if head == 'abc123':
        responses += [(0, ''), view('MERGED')]
    monkeypatch.setattr(orchestrate, 'call', fake_call(responses, calls))
    assert orchestrate.merge(SimpleNamespace(pr=7, sha=head), loaded) == (head != 'abc123')
    assert not any('/issues/' in str(call) for call in calls)


def test_merge_refuses_wrong_base_without_review_check(tmp_path, monkeypatch, capsys):
    loaded = settings(tmp_path, 'repo="o/r"')
    pr = json.loads(view()[1]) | {'baseRefName': 'stacked'}
    calls = []
    monkeypatch.setattr(orchestrate, 'call', fake_call([(0, json.dumps(pr))], calls))
    assert orchestrate.merge(SimpleNamespace(pr=7, sha='abc'), loaded) == 1
    assert 'stacked, not repository default branch main' in capsys.readouterr().err
    assert len(calls) == 1


@pytest.fixture
def review_pr(idle_ticket, monkeypatch):
    from dataclasses import replace
    ticket = idle_ticket
    ticket.config = replace(ticket.config, merge=config.Merge(required_checks=('ci',), review_check='review'))
    ticket.pull = {'number': 7, 'state': 'open', 'draft': False, 'base': {'ref': 'main'},
                   'head': {'sha': 'abc123'}, 'labels': [], 'updated_at': '2026-10-28T10:00:00Z',
                   'html_url': 'https://github.com/o/r/pull/7'}
    ticket.review = None
    ticket.ci = 'success'
    ticket.api_calls = []
    def call(settings, *args):
        ticket.api_calls.append(args)
        assert args[:3] == ('gh', 'api', 'graphql')
        pull = ticket.pull
        contexts = [{'name': 'ci', 'status': 'COMPLETED' if ticket.ci != 'pending' else 'IN_PROGRESS',
                     'conclusion': ticket.ci.upper() if ticket.ci != 'pending' else None, 'detailsUrl': 'https://ci'}]
        if ticket.review:
            contexts.append({'context': 'review', 'state': ticket.review.upper(), 'targetUrl': 'https://review'})
        pr = {'number': pull['number'], 'state': 'OPEN', 'isDraft': pull['draft'],
              'baseRefName': pull['base']['ref'], 'headRefOid': pull['head']['sha'],
              'updatedAt': pull['updated_at'], 'url': pull['html_url'],
              'labels': {'nodes': pull['labels'], 'pageInfo': {'hasNextPage': False}},
              'commits': {'nodes': [{'commit': {'oid': pull['head']['sha'], 'statusCheckRollup':
                  {'contexts': {'nodes': contexts, 'pageInfo': {'hasNextPage': False}}}}}]}}
        nodes = [dict(pr, number=n) for n in range(1, 17)] if getattr(ticket, 'sixteen', False) else [pr]
        data = [{'data': {'repository': {'defaultBranchRef': {'name': 'main'},
                'pullRequests': {'nodes': nodes, 'pageInfo': {'hasNextPage': False, 'endCursor': None}}}}}]
        return SimpleNamespace(returncode=0, stdout=json.dumps(data), stderr='')
    monkeypatch.setattr(orchestrate, 'call', call)
    monkeypatch.setattr(config, 'load', lambda: ticket.config)
    return ticket


@pytest.mark.parametrize('review, label, target, expected', [
    (None, None, 'Verifier', 'review-missing'), (None, 'Guest reviewer', 'Guest reviewer', 'review-missing'),
    ('failure', None, None, 'review-failed'), ('success', None, None, 'ready')])
def test_pr_watch_persists_deduplication_and_new_head_wakes(review_pr, monkeypatch, capsys, review, label, target, expected):
    ticket = review_pr
    ticket.review = review
    if label:
        ticket.pull['labels'] = [{'name': f'review:{label}'}]
    monkeypatch.setattr(watch, 'collect', lambda *args, **kwargs: [])
    monkeypatch.setattr(watch, 'stale', lambda *args: [])
    monkeypatch.setattr(watch, 'idle', lambda *args: ([], {}))
    monkeypatch.setattr(watch.time, 'sleep', lambda seconds: None)
    path = ticket.config.root / 'prs.json'
    args = ['watch', '--state', str(path), '--interval', '0', '--settle', '0'] + (['--for', target] if target else [])
    assert ding.main(args) == 0
    assert json.loads(path.read_text())['pr_reported'] == [f'7:abc123:{expected}']
    monkeypatch.setattr(watch, 'collect', lambda *args, **kwargs: [(watch.now(), 'other event', True)])
    assert ding.main(args) == 0
    assert capsys.readouterr().out.count(f'PR #7 {expected}') == 1
    ticket.pull['head']['sha'] = 'new123'
    assert ding.main(args) == 0
    assert f'7:new123:{expected}' in json.loads(path.read_text())['pr_reported']


@pytest.mark.parametrize('review', [None, 'success'])
def test_pr_backstop_survives_restart_and_metadata_changes(review_pr, monkeypatch, review):
    ticket = review_pr
    ticket.review = review
    ticket.pull['labels'] = [{'name': 'review:Unknown session'}]
    first, pending = watch.pr_wakes(ticket.config, 'o/r', None, set(), {}, set())
    reported = {key for _, _, key in first}
    ticket.clock.moment += timedelta(minutes=31)
    ticket.pull['updated_at'] = watch.now()
    found, _ = watch.pr_wakes(ticket.config, 'o/r', None, reported, json.loads(json.dumps(pending)), set())
    assert len(found) == 1 and 'overdue for 31 minutes' in found[0][1]
    assert watch.pr_wakes(ticket.config, 'o/r', None, reported | {found[0][2]}, pending, set())[0] == []


def test_waits_uses_readiness_and_routes_unconfigured_label(review_pr, capsys):
    review_pr.pull['labels'] = [{'name': 'review:Guest'}]
    assert ding.main(['waits', '--for', 'Guest', '--json']) == 0
    item, = json.loads(capsys.readouterr().out)
    assert item['kind'] == 'review-missing' and item['head'] == 'abc123'
    assert item['role'] == 'Guest' and 'missing' in item['summary']
    review_pr.review = 'success'
    review_pr.ci = 'failure'
    assert ding.main(['waits', '--json']) == 0
    item, = json.loads(capsys.readouterr().out)
    assert item['kind'] == 'blocked' and 'ci is failure' in item['summary']


@pytest.mark.parametrize('condition', ['quiet', 'running', 'tmux', 'newer', 'early', 'known', 'none', 'done', 'skip'])
def test_unrouted_wait_backstop(idle_ticket, condition):
    ticket = idle_ticket
    ticket.last['body'] = executor('Status: in progress\nWaiting on: Guest session\nKey numbers: 0\nNext: wait')
    if condition == 'running':
        ticket.board = ticket.board.rstrip('\n') + 'running\n'
    elif condition == 'tmux':
        ticket.panes = 'issue26|0|python'
    elif condition == 'newer':
        ticket.comments.append({'body': 'User: looking', 'created_at': '2026-10-28T11:45:00Z'})
        ticket.issues[0]['comments'] = 2
    elif condition == 'early':
        ticket.last['updated_at'] = '2026-10-28T11:45:00Z'
    elif condition in {'known', 'none'}:
        ticket.last['body'] = ticket.last['body'].replace('Guest session', 'Verifier' if condition == 'known' else 'none')
    elif condition == 'done':
        ticket.last['body'] = ticket.last['body'].replace('in progress', 'done')
    skip = {26} if condition == 'skip' else set()
    found = watch.unrouted_waits(ticket.config, 'o/r', ticket.config.root, set(), skip)
    assert bool(found) == (condition == 'quiet')
    if found:
        assert watch.unrouted_waits(ticket.config, 'o/r', ticket.config.root, {2601}, skip) == []


def test_unrouted_watch_persists_once_per_comment(idle_ticket, monkeypatch, capsys):
    ticket = idle_ticket
    ticket.last['body'] = executor('Status: in progress\nWaiting on: Guest session\nKey numbers: 0\nNext: wait')
    monkeypatch.setattr(config, 'load', lambda: ticket.config)
    monkeypatch.setattr(watch, 'collect', lambda *args: [])
    monkeypatch.setattr(watch, 'stale', lambda *args: [])
    monkeypatch.setattr(watch, 'idle', lambda *args: ([], {}))
    monkeypatch.setattr(watch.time, 'sleep', lambda seconds: None)
    path = ticket.config.root / 'unrouted.json'
    args = ['watch', '--state', str(path), '--settle', '0']
    assert ding.main(args) == 0
    assert json.loads(path.read_text())['unrouted_reported'] == [2601]
    monkeypatch.setattr(watch, 'collect', lambda *args: [(watch.now(), 'other', True)])
    assert ding.main(args) == 0
    assert capsys.readouterr().out.count('unrouted wait') == 1
    ticket.last['id'] = 2602
    ticket.clock.moment += timedelta(minutes=16)
    assert ding.main(args) == 0
    assert json.loads(path.read_text())['unrouted_reported'] == [2601, 2602]


def test_pr_backstop_timer_is_saved_without_advancing_comment_cursor(review_pr, monkeypatch):
    ticket = review_pr
    monkeypatch.setattr(watch, 'stale', lambda *args: [])
    monkeypatch.setattr(watch, 'idle', lambda *args: ([], {}))
    monkeypatch.setattr(watch.time, 'sleep', lambda seconds: None)
    calls = []
    def collect(*args):
        calls.append(1)
        if len(calls) > 1:
            raise RuntimeError('offline')
        return []
    monkeypatch.setattr(watch, 'collect', collect)
    path = ticket.config.root / 'timer.json'
    args = ['watch', '--state', str(path), '--since', '2026-10-28T09:00:00Z', '--max-errors', '1', '--settle', '0']
    assert ding.main(args) == 2
    state = json.loads(path.read_text())
    assert state['since'] == '2026-10-28T09:00:00Z'
    assert state['pr_observed'] == {'7:abc123:review-missing': '2026-10-28T12:00:00Z'}
    ticket.clock.moment += timedelta(minutes=31)
    monkeypatch.setattr(watch, 'collect', lambda *args: [])
    assert ding.main(args) == 0
    assert json.loads(path.read_text())['pr_reported'] == ['7:abc123:review-missing:overdue']


def test_pr_poll_failure_does_not_consume_events_or_state(review_pr, monkeypatch, capsys):
    path = review_pr.config.root / 'error.json'
    initial = json.dumps({'since': '2026-10-28T09:00:00Z', 'seen': [], 'pr_reported': []})
    path.write_text(initial)
    monkeypatch.setattr(watch, 'collect', lambda *args: [(watch.now(), 'do not consume', True)])
    monkeypatch.setattr(orchestrate, 'call', lambda *args: SimpleNamespace(returncode=1, stderr='offline', stdout=''))
    assert ding.main(['watch', '--state', str(path), '--max-errors', '1']) == 2
    assert path.read_text() == initial
    assert 'do not consume' not in capsys.readouterr().out


@pytest.mark.parametrize('payload', ['{}', 'not json', '{"default_branch":""}'])
def test_merge_refuses_missing_default_branch(tmp_path, monkeypatch, payload):
    loaded = settings(tmp_path, 'repo="o/r"')
    responses = [view()[1], payload]
    calls = []
    def call(config, *args):
        calls.append(args)
        return SimpleNamespace(returncode=0, stdout=responses.pop(0), stderr='')
    monkeypatch.setattr(orchestrate, 'call', call)
    assert orchestrate.merge(SimpleNamespace(pr=7, sha='abc'), loaded) == 1
    assert calls[-1] == ('gh', 'api', 'repos/o/r')


@pytest.mark.parametrize('stage', ['head', 'comment'])
def test_review_rejects_malformed_api_response(tmp_path, monkeypatch, capsys, stage):
    loaded = settings(tmp_path, 'repo="o/r"\n[merge]\nreview_check="review"')
    body = tmp_path / 'review.md'
    body.write_text('details')
    calls = []
    responses = [(0, '{}')] if stage == 'head' else [(0, '{"headRefOid":"abc123"}'), (0, '{}')]
    monkeypatch.setattr(orchestrate, 'call', fake_call(responses, calls))
    assert orchestrate.review(SimpleNamespace(pr=7, sha='abc', verdict='pass', body_file=body), loaded) == 1
    assert 'cannot read' in capsys.readouterr().err
    assert not any('/statuses/' in str(call) for call in calls)


def test_review_requires_config_before_any_call(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(orchestrate, 'call', lambda *args: pytest.fail('no gh call without review_check'))
    assert orchestrate.review(SimpleNamespace(), settings(tmp_path)) == 1
    assert 'requires [merge] review_check' in capsys.readouterr().err


@pytest.mark.parametrize('target', ['Orchestrator', 'Boss'])
def test_orchestrator_for_runs_all_backstops_and_collects_as_bare(review_pr, monkeypatch, target):
    from dataclasses import replace
    ticket = review_pr
    ticket.config = replace(ticket.config, roles=replace(ticket.config.roles, aliases={'Orchestrator': ('Boss',)}))
    ticket.review = 'failure'
    phases = []
    def collect(*args, **kwargs):
        assert not kwargs
        return []
    monkeypatch.setattr(watch, 'collect', collect)
    for name in ('stale', 'unanswered_design', 'unrouted_waits'):
        monkeypatch.setattr(watch, name, lambda *args, name=name: phases.append(name) or [])
    monkeypatch.setattr(watch, 'idle', lambda *args: (phases.append('idle') or [], {}))
    assert ding.main(['watch', '--for', target, '--state', str(ticket.config.root / 'boss.json')]) == 0
    assert set(phases) == {'stale', 'idle', 'unanswered_design', 'unrouted_waits'}
    assert '7:abc123:review-failed' in json.loads((ticket.config.root / 'boss.json').read_text())['pr_reported']


@pytest.mark.parametrize('condition', ['failed', 'base', 'pending'])
def test_reviewed_blocked_pr_wakes_or_waits_for_backstop(review_pr, condition):
    ticket = review_pr
    ticket.review = 'success'
    ticket.ci = 'pending' if condition == 'pending' else 'failure' if condition == 'failed' else 'success'
    if condition == 'base':
        ticket.pull['base']['ref'] = 'stacked'
    found, observed = watch.pr_wakes(ticket.config, 'o/r', None, set(), {}, set())
    assert bool(found) == (condition != 'pending')
    reported = {key for _, _, key in found}
    assert watch.pr_wakes(ticket.config, 'o/r', None, reported, observed, set())[0] == []
    ticket.clock.moment += timedelta(minutes=31)
    overdue, _ = watch.pr_wakes(ticket.config, 'o/r', None, reported, observed, set())
    assert len(overdue) == 1
    if condition == 'base':
        assert 'stacked' in overdue[0][1]


def test_sixteen_pr_poll_uses_at_most_three_gh_calls(review_pr):
    review_pr.sixteen = True
    assert len(watch.pr_waits(review_pr.config, 'o/r', set())) == 16
    assert len(review_pr.api_calls) <= 3
    assert '--paginate' in review_pr.api_calls[0]


@pytest.mark.parametrize('review', [None, 'success', 'failure'])
def test_waits_excludes_drafts_except_failed_review(review_pr, capsys, review):
    review_pr.pull['draft'] = True
    review_pr.review = review
    assert ding.main(['waits', '--json']) == 0
    assert bool(json.loads(capsys.readouterr().out)) == (review == 'failure')


@pytest.mark.parametrize('enabled', [False, True])
def test_review_comment_is_verifier_only_with_review_check(tmp_path, enabled):
    loaded = settings(tmp_path, 'repo="o/r"\n[merge]\nreview_check=' + ('"review"' if enabled else '""'))
    expected = loaded.roles.verifier if enabled else loaded.roles.user
    assert watch.signer('Reviewed e7870cd7: pass\n\nchecked', loaded) == expected
    assert watch.signer('Reviewed e7870cd7: changes requested, see below\n\nfindings', loaded) == expected
    assert watch.signer('Reviewed it: pass', loaded) == loaded.roles.user


def test_review_lines_follow_the_configured_wording(tmp_path, monkeypatch):
    loaded = settings(tmp_path, 'repo="o/r"\n[merge]\nreview_check="review"\n'
                                'review_pass="审过 {sha}：通过"\nreview_changes="审过 {sha}：有出入，见下"')
    assert watch.signer('审过 e7870cd7：通过\n\nchecked', loaded) == loaded.roles.verifier
    assert watch.signer('审过 e7870cd7:有出入,见下', loaded) == loaded.roles.verifier
    assert watch.signer('Reviewed e7870cd7: pass', loaded) == loaded.roles.user
    body = tmp_path / 'review.md'
    body.write_text('details')
    calls = []
    monkeypatch.setattr(orchestrate, 'call', fake_call([
        (0, '{"headRefOid":"abcdef0123"}'), (0, '{"html_url":"https://review"}'), (0, '{}')], calls))
    assert orchestrate.review(SimpleNamespace(pr=7, sha='abcdef01', verdict='changes', body_file=body), loaded) == 0
    assert calls[1][-1] == 'body=审过 abcdef01：有出入，见下\n\ndetails'


def test_handoff_words_default_to_english_and_are_configurable(tmp_path):
    english = settings(tmp_path, 'repo="o/r"')
    assert watch.role_wakes("Orchestrator: done\nhand to Designer", "Designer", english)
    assert not watch.role_wakes("Orchestrator: done\n交Designer", "Designer", english)
    chinese = settings(tmp_path, 'repo="o/r"\n[watch]\nhandoff = ["交"]')
    assert watch.role_wakes("Orchestrator: done\n交Designer", "Designer", chinese)
    with pytest.raises(ValueError, match="handoff must be a nonempty list"):
        settings(tmp_path, '[watch]\nhandoff = []')


def pr_states(monkeypatch, prs):
    """Answer `repos/o/r/pulls/N` from `prs`; a missing number is a 404."""
    original = watch.gh

    def gh(path):
        if path.startswith("repos/o/r/pulls/"):
            number = int(path.rsplit("/", 1)[1])
            if number not in prs:
                raise RuntimeError("gh: Not Found (HTTP 404)")
            return prs[number]
        return original(path)
    monkeypatch.setattr(watch, "gh", gh)


MERGED = {"state": "closed", "merged_at": "2026-11-02T00:00:00Z", "labels": [], "body": "Closes #26",
          "head": {"ref": "fix"}}
OTHER = {**MERGED, "body": "Closes #25"}  # another ticket's PR


@pytest.mark.parametrize("waiting, prs, roles", [
    ("核查、总编排、用户, PR #31", {31: MERGED}, ["用户"]),
    ("核查审 PR＃31，总编排合入", {31: {**MERGED, "merged_at": None}}, []),
    ("核查、总编排 https://github.com/o/r/pull/31", {31: MERGED}, []),
    ("核查审查PR31当前HEAD；总编排合入", {31: MERGED}, []),
    ("核查、总编排 PR #31", {31: {**MERGED, "body": "修复#26的问题"}}, []),
    ("核查、总编排 PR #31", {31: {**MERGED, "body": "see https://github.com/o/r/issues/26"}}, []),
    ("核查、总编排 PR #31", {31: {**MERGED, "body": "", "head": {"ref": "codex/issue26-fix"}}}, []),
    ("核查、总编排 PR #31", {31: {**MERGED, "body": "Closes #260"}}, ["核查", "总编排"]),
    ("核查、总编排 PR #31", {31: {"state": "open", "labels": []}}, ["核查", "总编排"]),
    ("核查、总编排 PR #31 PR #32", {31: MERGED, 32: {"state": "open", "labels": []}}, ["核查", "总编排"]),
    ("核查、总编排 https://github.com/x/y/pull/31", {}, ["核查", "总编排"]),
    ("核查、总编排 PR #33", {}, ["核查", "总编排"]),
    ("总设计审 PR #31", {31: {**MERGED, "labels": [{"name": "review:总设计"}]}}, []),
    ("总设计审 PR #31", {31: MERGED}, ["总设计"]),
    ("核查、总编排", {}, ["核查", "总编排"]),
])
def test_waits_drop_review_and_merge_rows_once_the_tickets_own_pr_is_finished(verifier_wait, monkeypatch, capsys,
                                                                             waiting, prs, roles):
    verifier_wait.last["body"] = executor(f"状态: 进行中\n在等: {waiting}\n关键数字: 1\n下一步: 等")
    pr_states(monkeypatch, prs)
    assert ding.main(["waits", "--json"]) == 0
    assert sorted(item["role"] for item in json.loads(capsys.readouterr().out)) == sorted(roles)


def test_a_wait_on_another_tickets_merged_pr_keeps_its_rows_and_says_so(verifier_wait, monkeypatch, capsys):
    # Human-centric-agents#1902: blocked on #1888's PR #1900 merging, asking the orchestrator to tell it.
    verifier_wait.last["body"] = executor("状态: 阻塞\n在等: #25（PR #31）合入 main；合入后请总编排告诉我\n关键数字: 0\n下一步: 等")
    pr_states(monkeypatch, {31: OTHER})
    assert ding.main(["waits", "--json"]) == 0
    [row] = json.loads(capsys.readouterr().out)
    assert row["role"] == "总编排" and row["summary"].endswith("(PR #31 merged)")


def test_compound_wait_drops_merged_own_pr_clause_and_keeps_live_clauses(verifier_wait, monkeypatch, capsys):
    verifier_wait.last["body"] = executor("状态: 阻塞\n在等: 核查审 PR #31；总编排合 PR #32\n关键数字: 0\n下一步: 等")
    pr_states(monkeypatch, {31: MERGED, 32: {"state": "open", "labels": []}})
    assert ding.main(["waits", "--json"]) == 0
    assert [item["role"] for item in json.loads(capsys.readouterr().out)] == ["总编排"]

    verifier_wait.last["body"] = executor("状态: 阻塞\n在等: 核查审 PR #31；总设计确认方案\n关键数字: 0\n下一步: 等")
    assert ding.main(["waits", "--json"]) == 0
    assert [item["role"] for item in json.loads(capsys.readouterr().out)] == ["总设计"]


def test_waits_flags_unclosed_done_tickets_after_24h_under_stalled(stalled_line, capsys):
    ticket = stalled_line
    ticket.pulls = []
    # 30 hours old: newer than 48h in-progress stalled threshold, older than 24h done threshold.
    recent_done = "2026-10-27T06:00:00Z"
    ticket.issues[0]["updated_at"] = recent_done
    ticket.issues[0]["labels"] = [{"name": "status:done"}]
    ticket.last.update(created_at=recent_done, updated_at=recent_done,
                       body=executor("状态: 完成\n在等: 无\n关键数字: 1\n下一步: 关票"))
    assert ding.main(["waits"]) == 0
    out = capsys.readouterr().out
    assert "stalled:" in out and "#26 stalled, not updated for 30 hours: done (unclosed):" in out
    assert ding.main(["waits", "--json"]) == 0
    [item] = json.loads(capsys.readouterr().out)
    assert item["kind"] == "stalled" and item["ticket"] == 26 and item["summary"].startswith("done (unclosed):")
    # Under 24h is not yet flagged as zombie done.
    ticket.issues[0]["updated_at"] = "2026-10-28T00:00:00Z"
    assert ding.main(["waits"]) == 0
    assert "stalled:" not in capsys.readouterr().out
    # --stalled-hours 0 disables it too.
    ticket.issues[0]["updated_at"] = recent_done
    assert ding.main(["waits", "--stalled-hours", "0"]) == 0
    assert "stalled:" not in capsys.readouterr().out


@pytest.mark.parametrize("prs, kept", [({31: MERGED}, False), ({31: OTHER}, True)])
def test_a_finished_pr_also_quiets_the_watch_backstop(verifier_wait, monkeypatch, prs, kept):
    verifier_wait.last["body"] = executor("状态: 进行中\n在等: 核查审 PR #31\n关键数字: 1\n下一步: 等")
    pr_states(monkeypatch, prs)
    assert bool(watch.unanswered_design(verifier_wait.config, "o/r", set(), set())) is kept


def pull(number, updated, draft=True, title="WIP"):
    return {"number": number, "draft": draft, "updated_at": updated, "title": title,
            "html_url": f"https://github.com/o/r/pull/{number}"}


@pytest.fixture
def stalled_line(verifier_wait):
    """Ticket #26 in progress with no wait, last touched 50 hours before the clock; drafts on either side of 48 h."""
    ticket = verifier_wait
    old = "2026-10-26T10:00:00Z"
    ticket.last.update(created_at=old, updated_at=old, body=executor("状态: 进行中\n在等: 无\n关键数字: 1\n下一步: 跑"))
    ticket.issues[0]["updated_at"] = old
    ticket.pulls = [pull(1350, "2026-10-25T12:00:00Z"), pull(1351, old, draft=False),
                    pull(1352, "2026-10-28T06:00:00Z")]
    return ticket


def test_waits_lists_stalled_drafts_and_tickets_that_name_no_wait(stalled_line, capsys):
    assert ding.main(["waits"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "stalled:",
        "PR #1350 stalled, not updated for 72 hours: draft: WIP https://github.com/o/r/pull/1350",
        f"#26 stalled, not updated for 50 hours: 状态: 进行中; 在等: 无 {stalled_line.last['html_url']}",
    ]
    assert ding.main(["waits", "--json"]) == 0
    found = json.loads(capsys.readouterr().out)
    assert [(item["kind"], item["pr"], item["ticket"], item["role"]) for item in found] == [
        ("stalled", True, 1350, "总编排"), ("stalled", False, 26, "总编排")]


@pytest.mark.parametrize("options, change", [
    (["--stalled-hours", "0"], None),
    (["--for", "核查"], None),
    (["--stalled-hours", "61"], None),
    ([], "在等: 核查"),
    ([], "状态: 阻塞\n在等: 无"),
    ([], "awaiting"),
])
def test_stalled_skips_waits_other_states_and_other_roles(stalled_line, capsys, options, change):
    ticket = stalled_line
    ticket.pulls = []
    if change == "awaiting":
        ticket.issues[0]["labels"] = [{"name": ticket.config.labels.awaiting_user}]
    elif change:
        ticket.last["body"] = executor(f"状态: 进行中\n{change}\n关键数字: 1\n下一步: 跑".replace("状态: 进行中\n状态", "状态"))
    assert ding.main(["waits", *options]) == 0
    assert "stalled" not in capsys.readouterr().out


@pytest.mark.parametrize("board, panes", [
    ("NAME\tCWD\tSTATUS\tISSUE\tHEAD\tRUN\n【#26】worker\t/r\tactive\t#26\thead\trunning\n", ""),
    ("NAME\tCWD\tSTATUS\tISSUE\tHEAD\tRUN\n", "issue26-occupy|0|python\n"),
])
def test_a_ticket_with_a_running_job_is_not_stalled(stalled_line, capsys, board, panes):
    # Human-centric-agents#1451: a resident job, quiet for 198 hours by design.
    stalled_line.pulls, stalled_line.board, stalled_line.panes = [], board, panes
    assert ding.main(["waits"]) == 0
    assert capsys.readouterr().out == ""


def test_the_orchestrator_hears_of_each_stalled_item_once_a_day(stalled_line, monkeypatch, capsys):
    ticket = stalled_line
    monkeypatch.setattr(watch.time, "sleep", lambda seconds: None)
    for name in ("collect",):
        monkeypatch.setattr(watch, name, lambda *args, **kwargs: [])
    for name in ("stale", "unanswered_design", "unrouted_waits", "missing_waiters"):
        monkeypatch.setattr(watch, name, lambda *args: [])
    monkeypatch.setattr(watch, "idle", lambda *args: ([], {}))
    path = ticket.config.root / "watch.json"
    arguments = ["watch", "--state", str(path), "--interval", "0", "--settle", "0"]
    assert ding.main(arguments) == 0
    assert capsys.readouterr().out.count("stalled, not updated") == 2
    assert json.loads(path.read_text())["stalled_reported"] == {"#26": "2026-10-28T12:00:00Z",
                                                                "PR #1350": "2026-10-28T12:00:00Z"}
    ticket.clock.moment += timedelta(hours=23)
    found, current = watch.stalled_wakes(ticket.config, "o/r", ticket.config.root, 48, json.loads(path.read_text())["stalled_reported"], set())
    assert found == [] and current == {"#26", "PR #1350"}
    ticket.clock.moment += timedelta(hours=2)
    assert ding.main(arguments) == 0
    assert capsys.readouterr().out.count("stalled, not updated") == 2


def test_watch_and_waits_take_stalled_hours(capsys):
    for command in ("watch", "waits"):
        with pytest.raises(SystemExit):
            ding.main([command, "--help"])
        assert "--stalled-hours" in capsys.readouterr().out
        with pytest.raises(SystemExit) as error:
            ding.main([command, "--stalled-hours", "-1"])
        assert error.value.code == 2


TWO_LINES = """repo = "o/r"
[roles.aliases]
"Training designer" = ["Training"]
[rule]
signatures = ["Designer: ", "Training designer: "]
"""
VERDICT = "Verifier: first batch matches the gates\n\n| gate | ok |\n"
STAGE_URL = "https://github.com/o/r/issues/42#issuecomment-901"


@pytest.fixture
def verdict(tmp_path, monkeypatch):
    """`ding review --ticket 42` offline: gh and `ding send` are doubles."""
    (tmp_path / config.FILE).write_text(TWO_LINES, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    state = SimpleNamespace(calls=[], sends=[], send_code=0, draft=tmp_path / "verdict.md")
    state.draft.write_text(VERDICT, encoding="utf-8")
    real_main = ding.main

    def run(word, responses, text=None):
        if text is not None:
            state.draft.write_text(text, encoding="utf-8")
        from dkitchen import verdict as module
        monkeypatch.setattr(module, "call", fake_call(list(responses), state.calls))
        return real_main(["review", "--ticket", "42", word, "--body-file", str(state.draft)])

    def main(argv):
        if argv[0] != "send":
            return real_main(argv)
        state.sends.append(argv)
        return state.send_code

    monkeypatch.setattr(ding, "main", main)
    state.run = run
    return state


def issue(body):
    return 0, json.dumps({"number": 42, "body": body})


def test_a_passing_stage_verdict_is_posted_and_told_to_the_executor(verdict, capsys):
    assert verdict.run("pass", [issue("Design: Designer"), (0, STAGE_URL + "\n")]) == 0
    assert capsys.readouterr().out == STAGE_URL + "\n"
    assert verdict.calls[0] == ("gh", "api", "repos/o/r/issues/42")
    posted = verdict.calls[1]
    assert posted[:6] == ("gh", "issue", "comment", "42", "--repo", "o/r")
    assert posted[7] == "Verifier: first batch matches the gates\nVerdict: pass\n\n| gate | ok |\n"
    assert verdict.sends == [["send", "o/r#42", "--from", "Verifier", "--message",
                              f"#42 Verdict: pass, see the ticket {STAGE_URL}\nVerifier: first batch matches the gates"]]


@pytest.mark.parametrize("bodies, design", [
    ([issue("Design: Training designer; reviewer: Designer\n\n## Problem")], "Training designer"),
    ([issue("Parent: #40\n"), issue("Design: Training; reviewer: Verifier\n")], "Training designer"),
    ([issue("## Problem\nno line named")], "Designer"),
])
def test_changes_hand_the_ticket_to_its_design_line(verdict, capsys, bodies, design):
    assert verdict.run("changes", [*bodies, (0, STAGE_URL)]) == 0
    reads = verdict.calls[:-1]
    assert [call[2] for call in reads] == ["repos/o/r/issues/42", "repos/o/r/issues/40"][:len(reads)]
    body = verdict.calls[-1][7]
    assert body.split("\n")[:3] == ["Verifier: first batch matches the gates", "Verdict: changes requested",
                                    f"hand to {design}"]
    loaded = config.load()
    assert watch.changes_verdict(body, loaded)
    for name in watch.designer_roles(loaded):
        assert watch.role_wakes(body, name, loaded) is (name == design)
    assert verdict.sends[0][-1].startswith(f"#42 Verdict: changes requested, see the ticket {STAGE_URL}")


def test_the_orchestrator_wakes_on_changes_and_only_lists_a_pass(tmp_path, monkeypatch):
    loaded = settings(tmp_path, TWO_LINES)
    passed = "Verifier: ok\nVerdict: pass\n\ndetails"
    changed = "Verifier: gate 2 fails\nVerdict: changes requested\nhand to Designer\n\ndetails"
    comments = [comment(41, passed), comment(42, changed)]
    monkeypatch.setattr(watch, "gh", lambda path: comments if "/issues/comments" in path and "page=1" in path else [])
    found = watch.collect(loaded, "o/r", "2026-10-14T08:00:00Z", "2026-10-14T08:00:00Z", set(), set())
    assert [(line.split(":")[0], wakes) for _, line, wakes in found] == [
        ("#41 Verifier comment (verifier reports separately; for reference)", False),
        ("#42 Verifier comment (Verdict", True)]
    assert not watch.changes_verdict("User: x\nVerdict: changes requested", loaded)


@pytest.mark.parametrize("text, message", [
    ("Designer: x\n", "line 1 must start with 'Verifier: '"),
    ("  \n", "is empty"),
])
def test_a_stage_verdict_without_the_verifier_signature_posts_nothing(verdict, capsys, text, message):
    assert verdict.run("pass", [], text=text) == 1
    assert message in capsys.readouterr().err and verdict.calls == [] and verdict.sends == []


@pytest.mark.parametrize("code, exit_code, words", [
    (ding.NO_LISTENER_EXIT, 0, ["queued in the inbox of #42", "Do not resend"]),
    (1, 1, ["the notification to #42 failed", "the comment stays"]),
])
def test_a_stage_verdict_notification_outcome(verdict, capsys, code, exit_code, words):
    verdict.send_code = code
    assert verdict.run("pass", [issue(""), (0, STAGE_URL)]) == exit_code
    captured = capsys.readouterr()
    assert captured.out == STAGE_URL + "\n" and all(word in captured.err for word in words)


@pytest.fixture
def orca_notifications(tmp_path, monkeypatch):
    from dkitchen import orca, verdict

    monkeypatch.chdir(tmp_path)
    settings(tmp_path, 'repo = "o/r"')
    binding = {"repo": "o/r", "ticket": 42, "thread_id": THREAD, "host": orca.local_host(), "runtime_id": "test",
               "session_id": "local-chat", "worktree_id": f"project::{tmp_path}", "released": False, "pending": False}
    path = orca.executor_path(THREAD)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(binding))
    calls, addresses, sends, waits = [], [], [], []
    monkeypatch.setattr(rule, "call", fake_call([comment_pages(), (0, URL)], calls))
    monkeypatch.setattr(verdict, "call", fake_call([issue(""), (0, STAGE_URL)], calls))
    monkeypatch.setattr(orchestrate, "call", fake_call([(0, URL), (0, URL)], calls))
    monkeypatch.setattr(ding, "gh_json", lambda argv: {"body": ""})

    def owners(resource):
        assert resource.startswith("repos/o/r/issues/")
        if "/43/" in resource:
            return [{"body": "Claude owner: native-executor"}]
        return [{"body": f"Codex owner: {THREAD}\nCodex session: {THREAD}\nOrca executor: {THREAD}"}]

    def address(thread):
        assert thread == THREAD
        addresses.append(thread)
        return binding

    def send(row, message):
        assert row == binding
        sends.append(message)
        return {"request_id": f"request-{len(sends)}", "message_id": f"message-{len(sends)}"}

    def wait(row, request):
        assert row == binding
        waits.append(request)
        return {"request_id": request, "state": "timed_out", "outcome": None}

    monkeypatch.setattr(ding, "gh_records", owners)
    monkeypatch.setattr(ding, "socket_for_thread", lambda *a: pytest.fail("unexpected App Server lookup"))
    monkeypatch.setattr(orca, "executor_address", address)
    monkeypatch.setattr(orca, "send_executor", send)
    monkeypatch.setattr(orca, "wait_executor", wait)
    return SimpleNamespace(calls=calls, addresses=addresses, sends=sends, waits=waits)


def test_orca_notifications_pin_the_ticket_and_keep_distinct_pending_receipts(orca_notifications, tmp_path):
    from dkitchen import inbox

    f = orca_notifications
    draft = tmp_path / "draft.md"
    draft.write_text("Designer: proceed\nType: actionable\n")
    settings(tmp_path, 'repo = "o/other"')
    assert ding.main(["rule", "42", str(draft), "--repo", "o/r", "--offline", "--root", str(tmp_path)]) == 0
    settings(tmp_path, 'repo = "o/r"')
    draft.write_text(VERDICT)
    assert ding.main(["review", "--ticket", "42", "pass", "--body-file", str(draft)]) == 0
    assert ding.main(["relay", "42", "--queue", "--message", "stage 2"]) == 0
    assert [text.splitlines()[0] for text in f.sends] == ["[from Designer]", "[from Verifier]", "[from Orchestrator]"]
    assert URL in f.sends[0] and STAGE_URL in f.sends[1] and f.sends[2].endswith("Orchestrator: stage 2")
    assert len([call for call in f.calls if call[:3] == ("gh", "issue", "comment")]) == 3
    results = [event for event in inbox.events(ding.sent_log()) if event["event"] == "send_result"]
    assert len({event["client_message_id"] for event in results}) == 3
    assert [event["message_id"] for event in results] == ["message-1", "message-2", "message-3"]
    assert [event["request_id"] for event in results] == f.waits == ["request-1", "request-2", "request-3"]
    assert all(e["outcome"] == "accepted" and e["wait_state"] == "timed_out" for e in results)
    assert ding.main(["relay", "43", "--queue", "--message", "native only"]) == 0
    assert inbox.take("native-executor")[0]["text"].endswith("Orchestrator: native only")
    assert len(f.sends) == len(f.waits) == 3


@pytest.mark.parametrize("mode", [[], ["--interrupt"], ["--queue", "--interrupt"], ["--queue", "--to", "claude:other"]])
def test_orca_relay_requires_queue_before_contact_or_comment(orca_notifications, mode, capsys):
    f = orca_notifications
    assert ding.main(["relay", "42", "--message", "keep old messages", *mode]) == 1
    assert "relay --queue" in capsys.readouterr().err
    assert not f.addresses and not f.sends and not f.waits and not f.calls
    assert ding.main(["relay", "42", "--message", "keep old messages", "--queue"]) == 0
    assert len(f.sends) == len(f.waits) == len(f.calls) == 1


def test_orca_verdict_without_delivery_confirmation_keeps_one_comment(orca_notifications, tmp_path, monkeypatch, capsys):
    from dkitchen import orca

    f = orca_notifications
    draft = tmp_path / "verdict.md"
    draft.write_text(VERDICT)

    def lose_receipt(row, message):
        f.sends.append(message)
        raise orca.ExecutorError("lost response")

    monkeypatch.setattr(orca, "send_executor", lose_receipt)
    assert ding.main(["review", "--ticket", "42", "pass", "--body-file", str(draft)]) == 1
    output = capsys.readouterr()
    assert output.out == STAGE_URL + "\n"
    assert "Do not repost" in output.err and "ding delivery ID" in output.err
    assert len(f.sends) == 1 and not f.waits
    assert [call[:3] for call in f.calls] == [("gh", "api", "repos/o/r/issues/42"), ("gh", "issue", "comment")]


@pytest.mark.parametrize("argv", [
    ["review", "7", "pass"],
    ["review", "--ticket", "42", "ok"],
    ["review", "x", "abc", "pass"],
])
def test_review_arguments_must_fit_one_shape(argv, tmp_path, capsys):
    with pytest.raises(SystemExit):
        ding.main([*argv, "--body-file", str(tmp_path / "b.md")])
    assert "review" in capsys.readouterr().err


@pytest.mark.parametrize("word", ["pass", "changes"])
def test_a_stage_verdict_on_a_pr_number_posts_nothing_and_names_the_pr_form(verdict, capsys, word):
    pr = (0, json.dumps({"number": 42, "body": "Closes #40", "pull_request": {"url": "u"}}))
    assert verdict.run(word, [pr]) == 1
    error = capsys.readouterr().err
    assert "#42 is a PR, not a ticket" in error and f"ding review 42 <SHA> {word}" in error
    assert len(verdict.calls) == 1 and verdict.sends == []


ROLE_CONFIG = 'repo = "o/r"\n[roles]\ndesigner = "总设计师"\n[roles.aliases]\n"总设计师" = ["总设计"]\n'
FIRST, SECOND = "local_11111111-aaaa", "local_22222222-bbbb"


def as_session(monkeypatch, session):
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID", raising=False)
    if session is None:
        monkeypatch.delenv("CLAUDE_CODE_HOST_SESSION_ID", raising=False)
    else:
        monkeypatch.setenv("CLAUDE_CODE_HOST_SESSION_ID", session)


def role_main(tmp_path, monkeypatch, *words, text=ROLE_CONFIG):
    loaded = settings(tmp_path, text)
    monkeypatch.setattr(config, "load", lambda *args: loaded)
    return ding.main(["role", *words])


def test_role_take_records_the_caller_and_resolves_aliases(tmp_path, monkeypatch, capsys):
    as_session(monkeypatch, FIRST)
    assert role_main(tmp_path, monkeypatch, "take", "总设计") == 0
    assert "no previous holder" in capsys.readouterr().out
    for name in ("总设计师", "总设计"):
        assert role_main(tmp_path, monkeypatch, name) == 0
        assert capsys.readouterr().out == f"{FIRST}\n"
    assert role_main(tmp_path, monkeypatch) == 0
    fields = capsys.readouterr().out.strip().split("\t")
    assert fields[:4] == ["总设计师", "claude", FIRST, "no-waiter"] and len(fields) == 5


def test_second_take_replaces_the_holder_and_keeps_the_first_as_previous(tmp_path, monkeypatch, capsys):
    as_session(monkeypatch, FIRST)
    assert role_main(tmp_path, monkeypatch, "take", "总设计师") == 0
    as_session(monkeypatch, SECOND)
    assert role_main(tmp_path, monkeypatch, "take", "总设计") == 0
    assert f"previous holder: claude session {FIRST}" in capsys.readouterr().out
    from dkitchen import roles
    records = [json.loads(line) for line in roles.registry("o/r").read_text().splitlines()]
    assert [record["id"] for record in records] == [FIRST, SECOND]
    assert records[1]["previous"]["id"] == FIRST and records[1]["role"] == "总设计师"
    assert role_main(tmp_path, monkeypatch, "总设计") == 0
    assert capsys.readouterr().out == f"{SECOND}\n"


@pytest.mark.parametrize("session, name", [(None, "总设计师"), (FIRST, "nobody-here"), (FIRST, "Executor"), (FIRST, "User")])
def test_role_take_refuses_without_a_session_or_an_unknown_name(tmp_path, monkeypatch, capsys, session, name):
    as_session(monkeypatch, session)
    assert role_main(tmp_path, monkeypatch, "take", name) == 1
    from dkitchen import roles
    assert not roles.registry("o/r").exists()
    if session:
        assert "choose one of: Orchestrator, 总设计师, Verifier" in capsys.readouterr().err


@pytest.mark.parametrize("name", ["Executor", "User"])
def test_role_lookup_refuses_the_executor_and_the_user(tmp_path, monkeypatch, capsys, name):
    assert role_main(tmp_path, monkeypatch, name) == 1
    assert "is not a role here" in capsys.readouterr().err


def test_role_nobody_has_taken_exits_nonzero(tmp_path, monkeypatch, capsys):
    assert role_main(tmp_path, monkeypatch, "Verifier") == 1
    assert "nobody has taken Verifier" in capsys.readouterr().err


def test_two_repositories_keep_separate_registries(tmp_path, monkeypatch, capsys):
    as_session(monkeypatch, FIRST)
    def run(repo, *words):
        loaded = config.Config(root=tmp_path, repo=repo)
        monkeypatch.setattr(config, "load", lambda *args: loaded)
        return ding.main(["role", *words])
    assert run("o/one", "take", "Verifier") == 0
    assert run("o/two", "Verifier") == 1
    assert run("o/one", "Verifier") == 0


def role_watch(tmp_path, monkeypatch, collect=lambda *args, **kwargs: [(watch.now(), "matching comment", True)]):
    loaded = settings(tmp_path, ROLE_CONFIG)
    monkeypatch.setattr(watch, "collect", collect)
    monkeypatch.setattr(watch, "pr_wakes", lambda *args: ([], {}))
    monkeypatch.setattr(watch.time, "sleep", lambda seconds: None)
    args = SimpleNamespace(state=None, checkout=None, since=None, skip_issue=[], role="总设计",
                           interval=90, settle=0, stale_hours=6, stale_every=3600, max_errors=2, stalled_hours=48)
    return watch.watch(args, loaded)


def take_role(tmp_path, monkeypatch, session):
    as_session(monkeypatch, session)
    assert role_main(tmp_path, monkeypatch, "take", "总设计师") == 0


def test_role_registry_without_generation_remains_deliverable(tmp_path, monkeypatch):
    from dkitchen import inbox, roles
    path = roles.registry("o/r")
    ding.append_jsonl(path, {"role": "总设计师", "kind": "claude", "id": FIRST, "taken_at": "2025-01-01T00:00:00Z"})
    take_role(tmp_path, monkeypatch, FIRST)
    assert ding.main(["send", "--role", "总设计", "legacy"]) == ding.NO_LISTENER_EXIT
    message, = inbox.pending(FIRST)
    assert message["generation"] == 0
    take_role(tmp_path, monkeypatch, SECOND)
    assert roles.holder("总设计师", "o/r")["generation"] == 1
    assert not inbox.pending(FIRST)


def test_role_generation_survives_retake_and_expires_old_watch(tmp_path, monkeypatch):
    from dkitchen import roles
    take_role(tmp_path, monkeypatch, FIRST)
    check = watch.holder_check(config.load(), "o/r", "总设计")
    assert check() is None
    first = roles.holder("总设计师", "o/r")["generation"]
    take_role(tmp_path, monkeypatch, FIRST)
    assert check() is None
    take_role(tmp_path, monkeypatch, SECOND)
    take_role(tmp_path, monkeypatch, FIRST)
    assert check() is not None
    assert roles.holder("总设计师", "o/r")["generation"] == first + 2


def test_role_watch_drops_in_flight_batch_after_return_to_same_holder(tmp_path, monkeypatch, capsys):
    take_role(tmp_path, monkeypatch, FIRST)

    def collect(*args, **kwargs):
        take_role(tmp_path, monkeypatch, SECOND)
        take_role(tmp_path, monkeypatch, FIRST)
        return [(watch.now(), "new batch", True)]

    assert role_watch(tmp_path, monkeypatch, collect=collect) == 3
    assert "new batch" not in capsys.readouterr().out
    assert not watch.default_state("o/r", "总设计").exists()


def test_codex_handoff_reports_unconfirmed_delivery_without_holding_lock(tmp_path, monkeypatch, capsys):
    from dkitchen import roles
    monkeypatch.setenv("CODEX_THREAD_ID", "11111111-2222-4333-8444-555555555555")
    assert role_main(tmp_path, monkeypatch, "take", "总设计") == 0
    sent = []

    def deliver(tid, message, path, client_id, **modes):
        sent.append(client_id)
        with roles.registry("o/r").open() as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if message.endswith("first"):
            return {"outcome": "started", "error": None}
        take_role(tmp_path, monkeypatch, FIRST)
        return {"outcome": "unknown", "error": "connection lost"}

    monkeypatch.setattr(ding, "deliver_message", deliver)
    for text in ("first", "second"):
        assert ding.main(["send", "--role", "总设计", "--socket", "/fake", "--message", text]) == (
            0 if text == "first" else 1)
    captured = capsys.readouterr()
    assert len(sent) == 2
    assert f"ding delivery {sent[1]}" in captured.out and sent[0] not in captured.out


@pytest.mark.parametrize("outcome", ["queued_behind_active", "unknown"])
def test_codex_role_supersede_waits_for_replacement(tmp_path, monkeypatch, outcome):
    from dkitchen import roles
    monkeypatch.setenv("CODEX_THREAD_ID", "11111111-2222-4333-8444-555555555555")
    assert role_main(tmp_path, monkeypatch, "take", "总设计") == 0
    assignment = roles.assignment("总设计", config.load())
    ids, removed = [], []

    def deliver(tid, message, path, client_id, **modes):
        ids.append(client_id)
        return {"outcome": "queued_behind_active" if len(ids) == 1 else outcome,
                "queued_submission_id": f"q{len(ids)}", "error": None}

    def supersede(tid, path, earlier):
        assert len(ids) == 2
        removed.extend(earlier)
        return [{"client_message_id": earlier["q1"], "queued_submission_id": "q1", "deleted": True}]

    monkeypatch.setattr(ding, "deliver_message", deliver)
    monkeypatch.setattr(ding, "supersede_queued", supersede)
    args = ["send", "--role", "总设计", "--socket", "/fake", "--from", "test"]
    assert ding.main([*args, "first"]) == 0
    assert ding.main([*args, "--supersede", "second"]) == int(outcome == "unknown")
    assert removed == ([] if outcome == "unknown" else ["q1"])
    assert ding.unconfirmed_sends(assignment) == (set(ids) if outcome == "unknown" else {ids[1]})


def test_watch_from_a_non_holder_refuses_to_start(tmp_path, monkeypatch, capsys):
    take_role(tmp_path, monkeypatch, FIRST)
    as_session(monkeypatch, SECOND)
    assert role_watch(tmp_path, monkeypatch, collect=lambda *args, **kwargs: pytest.fail("polled")) == 3
    assert f"role 总设计师 is held by {FIRST} since" in capsys.readouterr().err
    assert not watch.default_state("o/r", "总设计").exists()


def test_watch_from_the_holder_runs_and_exits_once_another_session_takes_the_role(tmp_path, monkeypatch, capsys):
    take_role(tmp_path, monkeypatch, FIRST)
    assert role_watch(tmp_path, monkeypatch) == 0
    assert "matching comment" in capsys.readouterr().out
    polls = []
    def collect(*args, **kwargs):
        if not polls:
            as_session(monkeypatch, SECOND)
            take_role(tmp_path, monkeypatch, SECOND)
            as_session(monkeypatch, FIRST)
        polls.append(1)
        return []
    assert role_watch(tmp_path, monkeypatch, collect=collect) == 3
    assert f"role 总设计师 is held by {SECOND} since" in capsys.readouterr().out
    assert len(polls) == 1


@pytest.mark.parametrize("session", [None, FIRST])
def test_watch_without_a_holder_or_session_runs_and_warns_once(tmp_path, monkeypatch, capsys, session):
    as_session(monkeypatch, session)
    calls = []
    def collect(*args, **kwargs):
        calls.append(1)
        return [(watch.now(), "matching comment", True)] if len(calls) > 3 else []
    assert role_watch(tmp_path, monkeypatch, collect=collect) == 0
    err = capsys.readouterr().err
    assert err.count("nobody has taken 总设计师" if session else "no Claude Code, Antigravity (agy), or Codex session id") == 1


ROLES_TOML = '[{}]\ndesigner = "总设计师"\nverifier = "核查"\nseparator = "："\n[{}.aliases]\n"总设计师" = ["总设计"]\n'


def test_a_stations_section_reads_as_roles_and_warns_once_per_command(tmp_path, monkeypatch, capsys):
    import subprocess
    current, old = tmp_path / "current", tmp_path / "old"
    for root, section in ((current, "roles"), (old, "stations")):
        root.mkdir()
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        (root / config.FILE).write_text('repo = "o/r"\n' + ROLES_TOML.format(section, section), encoding="utf-8")
    assert config.load(old).roles == config.load(current).roles
    assert capsys.readouterr().err.count("[stations] is now [roles]") == 1
    monkeypatch.chdir(old)
    monkeypatch.setattr(config, "RENAME_WARNED", set())
    monkeypatch.setenv("CLAUDE_CODE_HOST_SESSION_ID", "local_1")
    assert ding.main(["role", "take", "总设计"]) == 0
    assert ding.main(["role", "总设计师"]) == 0
    captured = capsys.readouterr()
    assert captured.out.endswith("local_1\n")
    assert captured.err == ".dkitchen.toml: [stations] is now [roles]; rename the section\n"


def test_stations_and_roles_together_are_refused(tmp_path):
    (tmp_path / config.FILE).write_text(ROLES_TOML.format("roles", "roles") + '[stations]\nuser = "用户"\n',
                                        encoding="utf-8")
    with pytest.raises(ValueError, match=r"\[stations\] and \[roles\]"):
        config.load(tmp_path)


def test_role_to_prints_inbox_targets_for_claude_and_agy_and_lists_waiter_status(tmp_path, monkeypatch, capsys):
    import fcntl
    from dkitchen import inbox
    agy_id = "22222222-3333-4444-8555-666666666666"
    take_role(tmp_path, monkeypatch, FIRST)
    capsys.readouterr()
    assert role_main(tmp_path, monkeypatch, "总设计", "--to") == 0
    assert capsys.readouterr().out == f"claude:{FIRST}\n"
    assert role_main(tmp_path, monkeypatch, "总设计") == 0
    assert capsys.readouterr().out == f"{FIRST}\n"

    as_session(monkeypatch, None)
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", agy_id)
    assert role_main(tmp_path, monkeypatch, "take", "Verifier") == 0
    capsys.readouterr()
    assert role_main(tmp_path, monkeypatch, "Verifier", "--to") == 0
    assert capsys.readouterr().out == f"agy:{agy_id}\n"

    # Hold the agy session's inbox lock to verify `waiting` vs `no-waiter` in `ding role` listing.
    _, lock, _ = inbox.paths(agy_id)
    lock.parent.mkdir(parents=True, exist_ok=True)
    with open(lock, "a+") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        assert role_main(tmp_path, monkeypatch) == 0
        lines = {row.split("\t")[0]: row.split("\t") for row in capsys.readouterr().out.splitlines()}
    assert lines["总设计师"][:4] == ["总设计师", "claude", FIRST, "no-waiter"]
    assert lines["Verifier"][:4] == ["Verifier", "agy", agy_id, "waiting"]


def test_role_handover_between_claude_and_agy_stops_old_watch(tmp_path, monkeypatch, capsys):
    agy_id = "33333333-4444-4555-8666-777777777777"
    take_role(tmp_path, monkeypatch, FIRST)
    polls = []

    def collect(*args, **kwargs):
        if not polls:
            as_session(monkeypatch, None)
            monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", agy_id)
            assert role_main(tmp_path, monkeypatch, "take", "总设计师") == 0
            as_session(monkeypatch, FIRST)
        polls.append(1)
        return []

    assert role_watch(tmp_path, monkeypatch, collect=collect) == 3
    assert f"role 总设计师 is held by {agy_id} since" in capsys.readouterr().out


def test_role_to_prints_a_codex_holders_thread_id(tmp_path, monkeypatch, capsys):
    thread = "019a0000-0000-7000-8000-000000000001"
    as_session(monkeypatch, None)
    monkeypatch.setenv("CODEX_THREAD_ID", thread)
    assert role_main(tmp_path, monkeypatch, "take", "总设计") == 0
    capsys.readouterr()
    assert role_main(tmp_path, monkeypatch, "总设计", "--to") == 0
    assert capsys.readouterr().out == f"{thread}\n"
    assert role_main(tmp_path, monkeypatch) == 0
    assert capsys.readouterr().out.strip().split("\t")[:4] == ["总设计师", "codex", thread, "codex"]


def test_role_to_without_a_holder_exits_nonzero(tmp_path, monkeypatch, capsys):
    assert role_main(tmp_path, monkeypatch, "Verifier", "--to") == 1
    assert "nobody has taken Verifier" in capsys.readouterr().err


@pytest.mark.parametrize("name, error", [("总编排", "nobody has taken 总编排"), ("执行者", "is not a role here")])
def test_rule_notify_role_fails_before_posting_when_unavailable(ruling, capsys, name, error):
    assert ruling.run([], "--notify-role", name) == 1
    assert error in capsys.readouterr().err
    assert ruling.calls == [] and ruling.sends == []


def test_rule_notify_role_sends_by_role_after_posting(ruling, monkeypatch, capsys):
    from dkitchen import inbox
    agy_id = "44444444-5555-4666-8777-888888888888"
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", agy_id)
    assert ding.main(["role", "take", "总编排"]) == 0
    capsys.readouterr()

    assert ruling.run([comment_pages(), (0, URL + "\n")], "--notify-role", "总编排") == 0
    assert len(ruling.calls) == 2
    message, = inbox.take(agy_id)
    assert message["role"] == "总编排" and message["text"] == "[from 总设计]\n" + DEFAULT_SEND[-1]


@pytest.mark.parametrize("edit_body", [False, True])
def test_rule_notify_role_follows_handoff_during_post(tree, monkeypatch, capsys, edit_body):
    from dkitchen import inbox

    monkeypatch.chdir(tree)
    settings(tree, RULING)
    (tree / "draft.md").write_text(REPLY, encoding="utf-8")
    args = ["rule", "42", "draft.md", "--root", str(tree), "--offline", "--notify-role", "总编排"]
    url = URL
    responses = [comment_pages(), (0, url)]
    if edit_body:
        (tree / "base.md").write_text(BODY, encoding="utf-8")
        args.extend(["--edit-body", "--base", "base.md"])
        url = "https://github.com/o/r/issues/42"
        responses = [(0, BODY), (0, url), (0, REPLY)]
    gh = fake_call(responses, [])

    def take(session):
        with monkeypatch.context() as env, contextlib.redirect_stdout(None):
            as_session(env, session)
            assert ding.main(["role", "take", "总编排"]) == 0

    def post(config, *command):
        assert not inbox.pending(FIRST) and not inbox.pending(SECOND)
        result = gh(config, *command)
        if command[:2] == ("gh", "issue"):
            take(SECOND)
            (tree / ".dkitchen.toml").write_text('repo = "example/other"\n')
        return result

    take(FIRST)
    monkeypatch.setattr(rule, "call", post)
    assert ding.main(args) == 0
    assert not responses
    old, new = inbox.pending(FIRST), inbox.pending(SECOND)
    assert (len(old), len(new)) == (0, 1)
    assert new[0]["text"] == f"[from 总设计]\n#42 已答复，见票 {url}\n总设计：结论"
    captured = capsys.readouterr()
    assert captured.out == url + "\n"
    assert "no_listener" in captured.err and "Do not resend" in captured.err and FIRST not in captured.err


# A kitchen in its own repo, apart from the code repo

def run_git(root, *args):
    import subprocess
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=root,
                          check=True, capture_output=True, text=True).stdout.strip()


def checkout(path, remote):
    path.mkdir(parents=True)
    run_git(path, "init", "-q", "-b", "main")
    run_git(path, "remote", "add", "origin", remote)
    return path.resolve()


def split_pair(tmp_path, kitchen_text='repo = "me/kitchen"\ncode = "org/code"\n'):
    kitchen = checkout(tmp_path / "kitchen", "git@github.com:me/kitchen.git")
    (kitchen / config.FILE).write_text(kitchen_text, encoding="utf-8")
    code = checkout(tmp_path / "code", "https://github.com/org/code.git")
    (code / "README.md").write_text("code\n", encoding="utf-8")
    run_git(code, "add", "README.md")
    run_git(code, "commit", "-q", "-m", "first")
    return kitchen, code


def test_split_kitchen_names_both_repos(tmp_path):
    loaded = settings(tmp_path, 'repo = "me/kitchen"\ncode = "org/code"\nshared = true\n')
    assert loaded.split and loaded.shared
    assert (loaded.kitchen_repo(), loaded.code_repo(), loaded.repository()) == ("me/kitchen", "org/code", "me/kitchen")


def test_single_repo_kitchen_uses_one_repo_for_both(tmp_path):
    loaded = settings(tmp_path, 'repo = "o/r"\n')
    assert not loaded.split and not loaded.shared
    assert loaded.code_repo() == loaded.kitchen_repo() == "o/r"
    assert not settings(tmp_path, 'repo = "o/r"\ncode = "o/r"\n').split


MULTI = 'repo = "me/kitchen"\ncode_repositories = ["me/kitchen", "org/code", "org/lib"]\n'


@pytest.mark.parametrize("text", [
    'code_repositories = ["org/code"]',
    'repo = "me/kitchen"\ncode_repositories = "org/code"',
    'repo = "me/kitchen"\ncode_repositories = []',
    'repo = "me/kitchen"\ncode_repositories = ["org/code", "ORG/Code"]',
    'repo = "me/kitchen"\ncode_repositories = ["../code"]',
    'repo = "me/kitchen"\ncode = "org/code"\ncode_repositories = ["me/kitchen"]',
])
def test_multi_repo_invalid_declarations(tmp_path, text):
    with pytest.raises(ValueError, match="code_repositories|omit code"):
        settings(tmp_path, text)


def test_multi_repo_board_and_ticket_identity_from_each_checkout(tmp_path, monkeypatch, capsys):
    kitchen, code = split_pair(tmp_path, MULTI)
    lib = checkout(tmp_path / "lib", "git@github.com:ORG/Lib.git")
    worktree = tmp_path / "feature"
    run_git(code, "worktree", "add", "-q", str(worktree), "-b", "feature")
    monkeypatch.chdir(kitchen)
    for path in (worktree, lib):
        assert ding.main(["kitchen", "link", str(path)]) == 0
    for path, name, root in ((worktree, "org/code", code), (lib, "org/lib", lib), (kitchen, "me/kitchen", None)):
        monkeypatch.chdir(path)
        active = config.load()
        assert active.root == kitchen and ding.github_repository() == "me/kitchen"
        assert (active.code_repo(), active.code_root) == (name, root)
        assert [view.code_repo() for view in active.code_configs()] == ["me/kitchen", "org/code", "org/lib"]
        assert set(ding.repository_roots()) == {kitchen, code, worktree, lib}
        assert ding.main(["kitchen"]) == 0
        out = capsys.readouterr().out
        assert f"code repo: {name}\n" in out and str(code) in out and str(lib) in out


@pytest.mark.parametrize("path, error", [("code", "not linked"), ("missing", "--cwd")])
def test_multi_repo_rejects_unlinked_target_before_opening_child(tmp_path, monkeypatch, capsys, path, error):
    kitchen, _ = split_pair(tmp_path, MULTI)
    monkeypatch.chdir(kitchen)
    monkeypatch.setattr(ding, "create_sub_issue", lambda *a, **kw: pytest.fail("must not open a child"))
    assert ding.main(["new", "--parent", "41", "--cwd", str(tmp_path / path), "--name", "Run",
                      "--message", "Brief"]) == 1
    assert error in capsys.readouterr().err


def test_multi_repo_changed_origin_excludes_stale_checkout_and_blocks_claim(tmp_path, monkeypatch, capsys):
    kitchen, code, worktree = linked_pair(tmp_path, MULTI)
    run_git(code, "remote", "set-url", "origin", "https://github.com/fork/code.git")
    monkeypatch.chdir(kitchen)
    assert config.load().for_code("org/code").code_root is None
    assert ding.repository_roots() == [kitchen]
    monkeypatch.chdir(worktree)
    assert ding.main(["claim", "42"]) == 1
    assert "origin has changed" in capsys.readouterr().err


def test_multi_repo_rejects_wrong_clone_and_reassigned_link(tmp_path, monkeypatch, capsys):
    kitchen, code = split_pair(tmp_path, MULTI)
    monkeypatch.chdir(kitchen)
    assert ding.main(["kitchen", "link", str(code)]) == 0
    other = checkout(tmp_path / "other", "git@github.com:org/code.git")
    with pytest.raises(ValueError, match="not this checkout"):
        config.load(other)
    separate = checkout(tmp_path / "separate", "git@github.com:other/kitchen.git")
    (separate / config.FILE).write_text(MULTI.replace("me/kitchen", "other/kitchen"))
    monkeypatch.chdir(separate)
    assert ding.main(["kitchen", "link", str(code)]) == 1
    assert "already has a kitchen" in capsys.readouterr().err
    assert config.load(code).root == kitchen
    (kitchen / config.FILE).write_text(MULTI.replace(', "org/code"', ''))
    with pytest.raises(ValueError, match="no longer declares"):
        config.load(code)


def test_relink_after_moving_the_kitchen_checkout(tmp_path, monkeypatch):
    kitchen, code, worktree = linked_pair(tmp_path)
    moved = kitchen.rename(tmp_path / "moved")
    monkeypatch.chdir(moved)
    assert ding.main(["kitchen", "link", str(code)]) == 0
    assert config.load(worktree).root == moved


@pytest.mark.parametrize("url", ["git@github.com:org/code.git", "https://github.com/org/code", "https://github.com/org/code.git/",
                                 "ssh://git@github.com/org/code.git", "work-alias:org/code.git"])
def test_remote_urls_name_their_repo(url):
    from dkitchen import kitchens
    assert kitchens.repo_of_remote(url) == "org/code"


def test_link_lets_a_code_worktree_find_its_kitchen(tmp_path, monkeypatch, capsys):
    kitchen, code = split_pair(tmp_path)
    run_git(code, "worktree", "add", "-q", str(tmp_path / "wt"), "-b", "issue12")
    monkeypatch.chdir(kitchen)
    assert ding.main(["kitchen", "link", str(tmp_path / "wt")]) == 0
    assert "linked org/code" in capsys.readouterr().out
    for where in (code, tmp_path / "wt", code / "README.md"):
        loaded = config.load(where if where.is_dir() else where.parent)
        assert (loaded.root, loaded.code_root, loaded.code_repo()) == (kitchen, code, "org/code")
    assert config.load(kitchen).code_root == code
    monkeypatch.chdir(tmp_path / "wt")
    assert ding.main(["kitchen"]) == 0
    shown = capsys.readouterr().out
    assert f"kitchen: {kitchen}" in shown and "code repo: org/code" in shown and "found: through" in shown


def test_link_refuses_a_checkout_of_another_repo(tmp_path, monkeypatch, capsys):
    kitchen, _ = split_pair(tmp_path)
    other = checkout(tmp_path / "other", "git@github.com:org/other.git")
    monkeypatch.chdir(kitchen)
    assert ding.main(["kitchen", "link", str(other)]) == 1
    assert "is a checkout of org/other, not org/code" in capsys.readouterr().err


def test_link_needs_a_split_kitchen(tmp_path, monkeypatch, capsys):
    kitchen, code = split_pair(tmp_path, 'repo = "me/kitchen"\n')
    monkeypatch.chdir(kitchen)
    assert ding.main(["kitchen", "link", str(code)]) == 1
    assert "names no separate code repo" in capsys.readouterr().err
    monkeypatch.chdir(code)
    assert ding.main(["kitchen", "link", str(code)]) == 1
    assert "run `ding kitchen link` in the kitchen repo's checkout" in capsys.readouterr().err


def test_registry_overrides_a_code_repos_own_kitchen_file(tmp_path, monkeypatch, capsys):
    from dkitchen import kitchens
    kitchen, code = split_pair(tmp_path)
    (code / config.FILE).write_text('repo = "org/code"\n', encoding="utf-8")
    kitchens.write({"org/code": kitchens.Entry(kitchen=kitchen, code=code)})
    assert config.load(code).root == kitchen
    assert "is ignored: org/code is linked to the kitchen" in capsys.readouterr().err


def test_registry_entry_must_match_the_kitchens_code_repo(tmp_path):
    from dkitchen import kitchens
    kitchen, code = split_pair(tmp_path, 'repo = "me/kitchen"\ncode = "org/elsewhere"\n')
    kitchens.write({"org/code": kitchens.Entry(kitchen=kitchen, code=code)})
    with pytest.raises(ValueError, match="sets code = 'org/elsewhere'"):
        config.load(code)


def test_ticket_lookups_use_the_kitchen_repo_without_asking_gh(tmp_path, monkeypatch):
    from dkitchen import kitchens
    kitchen, code = split_pair(tmp_path)
    kitchens.write({"org/code": kitchens.Entry(kitchen=kitchen, code=code)})
    monkeypatch.setattr(ding, "gh_json", lambda *_: pytest.fail("must not ask gh"))
    monkeypatch.chdir(code)
    assert ding.github_repository() == "me/kitchen"


# Writing into the code repo: PR routes, verdicts, and outbound text

SHARED = 'repo = "me/kitchen"\ncode = "org/code"\nshared = true\n'
TICKET_WITH_PR = json.dumps([[{"body": "Status: in progress\n\nPR: org/code#7\n\nCodex session: t"},
                              {"body": "Code issue: org/code#5\nmore"}]])


def gh_router(monkeypatch, routes, calls):
    """Fake `call` everywhere: the first route whose words all appear in the command answers it."""
    from dkitchen import outbound, verdict

    def call(settings, *args):
        calls.append(args)
        joined = " ".join(args)
        for words, answer in routes:
            if all(word in joined for word in words):
                code, stdout = answer if isinstance(answer, tuple) else (0, answer)
                return SimpleNamespace(returncode=code, stdout=stdout, stderr="boom" if code else "")
        pytest.fail(f"unexpected call: {args}")
    for module in (orchestrate, verdict, outbound, night):
        monkeypatch.setattr(module, "call", call)


def test_merge_by_defaults_to_the_team_in_a_shared_code_repo(tmp_path, capsys):
    loaded = settings(tmp_path, SHARED)
    assert loaded.merger == "team"
    assert orchestrate.merge(SimpleNamespace(pr=7, sha="abc"), loaded) == 1
    assert "the team merges PRs in org/code" in capsys.readouterr().err
    assert settings(tmp_path, 'repo = "o/r"\n').merger == "orchestrator"
    assert settings(tmp_path, SHARED + '[merge]\nby = "orchestrator"\n').merger == "orchestrator"
    with pytest.raises(ValueError, match="by must be one of"):
        settings(tmp_path, '[merge]\nby = "anyone"\n')


def test_merge_reads_the_pr_from_the_code_repo(tmp_path, monkeypatch):
    loaded = settings(tmp_path, 'repo = "me/kitchen"\ncode = "org/code"\n')
    calls = []
    gh_router(monkeypatch, [(("pr", "view"), (1, ""))], calls)
    assert orchestrate.merge(SimpleNamespace(pr=7, sha="abc"), loaded) == 1
    assert calls[0][:6] == ("gh", "pr", "view", "7", "--repo", "org/code")


def test_multi_repo_explicit_member_retains_shared_review_and_merge_policy(tmp_path, capsys):
    loaded = settings(tmp_path, SHARED + 'code_repositories = ["org/lib"]\n')
    assert loaded.code_repo() == "org/code"
    args = SimpleNamespace(repo="ORG/Lib", pr=7, sha="abc")
    assert orchestrate.review(args, loaded) == 1
    assert "org/lib is shared" in capsys.readouterr().err
    assert orchestrate.merge(args, loaded) == 1
    assert "the team merges PRs in org/lib" in capsys.readouterr().err


def test_multi_repo_pr_from_external_worktree_records_link_on_kitchen_ticket(tmp_path, monkeypatch):
    from dkitchen import inbox, outbound
    _, _, worktree = linked_pair(tmp_path, MULTI)
    monkeypatch.chdir(worktree)
    draft = tmp_path / "body.md"
    draft.write_text("Fix the loader.\n")
    calls = []
    gh_router(monkeypatch, [
        (("--paginate", "me/kitchen/issues/42/comments"), "[]"),
        (("repos/me/kitchen/issues/42",), json.dumps({"body": "Goal"})),
        (("pr", "create", "--repo org/code"), "https://github.com/org/code/pull/45\n"),
        (("issue", "comment", "42", "--repo me/kitchen"), "ok"),
    ], calls)
    monkeypatch.setattr(outbound, "pushed_branch", lambda: "fix-loader")
    monkeypatch.setattr(inbox, "current_session", lambda environ=None: ("codex", "019a-thread"))
    assert ding.main(["pr", "42", "--title", "Fix loader", "--body-file", str(draft)]) == 0
    assert "PR: org/code#45" in calls[-1][-1]


def shared_review(tmp_path, monkeypatch, comments=TICKET_WITH_PR):
    loaded = settings(tmp_path, SHARED)
    draft = tmp_path / "review.md"
    draft.write_text("Verifier: the change holds\n\ndetails\n", encoding="utf-8")
    calls, sent = [], []
    gh_router(monkeypatch, [
        (("pr", "view", "org/code"), json.dumps({"headRefOid": "abcdef1234567"})),
        (("--paginate", "me/kitchen/issues/42/comments"), comments),
        (("repos/me/kitchen/issues/42",), json.dumps({"body": "Goal"})),
        (("issue", "comment", "42", "me/kitchen"), "https://github.com/me/kitchen/issues/42#issuecomment-1"),
    ], calls)
    monkeypatch.setattr(rule, "deliver", lambda *args, **kw: sent.append(args) or 0)
    args = SimpleNamespace(pr=7, sha="abcdef", verdict="pass", ticket=42, body_file=draft)
    return loaded, args, calls, sent


def test_shared_pr_verdict_goes_on_the_ticket(tmp_path, monkeypatch):
    loaded, args, calls, sent = shared_review(tmp_path, monkeypatch)
    assert orchestrate.review(args, loaded) == 0
    body = next(call[-1] for call in calls if call[:3] == ("gh", "issue", "comment"))
    assert body.startswith("Verifier: the change holds\nVerdict: pass\nReviewed abcdef12: pass (org/code#7)\n")
    assert not any("statuses" in " ".join(call) for call in calls)
    assert sent and sent[0][0] == "#42"


def test_shared_pr_verdict_needs_the_tickets_pr_line(tmp_path, monkeypatch, capsys):
    loaded, args, calls, _ = shared_review(tmp_path, monkeypatch, comments=json.dumps([[{"body": "nothing"}]]))
    assert orchestrate.review(args, loaded) == 1
    assert "has no PR line for org/code#7" in capsys.readouterr().err
    assert not any(call[:3] == ("gh", "issue", "comment") for call in calls)


def test_pr_verdict_ticket_flag_follows_whether_the_repo_is_shared(tmp_path, capsys):
    shared = settings(tmp_path, SHARED)
    assert orchestrate.review(SimpleNamespace(pr=7, sha="a", verdict="pass", ticket=None, body_file=None), shared) == 1
    assert "add --ticket N" in capsys.readouterr().err
    own = settings(tmp_path, 'repo = "o/r"\n[merge]\nreview_check = "review"\n')
    assert orchestrate.review(SimpleNamespace(pr=7, sha="a", verdict="pass", ticket=42, body_file=None), own) == 1
    assert "drop --ticket" in capsys.readouterr().err


@pytest.mark.parametrize(("text", "found"), [
    ("Fix the loader\n\nDesigner: please look", "opens with the Designer signature"),
    ("Fix the loader\n\n## Verifier: PR 14 holds", "opens with the Verifier signature"),
    ("Fix the loader\n\n> Designer: please look", "opens with the Designer signature"),
    ("Fix\n\nCodex session: 019a", "kitchen marker 'Codex session:'"),
    ("Fix\nStatus: done\nWaiting on: none\n", "are a status block"),
    ("Fix, see https://github.com/me/kitchen/issues/3", "names the kitchen repo me/kitchen"),
    ("Fixes #12", "bare #12"),
])
def test_outbound_text_with_kitchen_internals_is_refused(tmp_path, text, found):
    from dkitchen import outbound
    problems = outbound.leaks(settings(tmp_path, SHARED), text, {5})
    assert any(found in problem for problem in problems), problems


SPLIT_CHINESE = CHINESE.replace('repo = "o/r"', 'repo = "me/kitchen"\ncode = "org/code"') + """
[roles.aliases]
"总设计" = ["训练设计"]
"""


@pytest.mark.parametrize(("text", "role"), [
    ("结论：通过。合并由总编排做。", "总编排"),
    ("总设计的代码审阅见那张票。", "总设计"),
    ("结果和执行者的逐字节相同。", "执行者"),
    ("这个 PR 现在已不是草稿，在等核查。", "核查"),
    ("## 说明：请训练设计再看一遍", "训练设计"),
])
def test_outbound_text_naming_a_role_mid_line_is_refused(tmp_path, text, role):
    from dkitchen import outbound
    problems = outbound.leaks(settings(tmp_path, SPLIT_CHINESE), text, set())
    assert problems == [f"line 1 names the {role} role; say what was done or what is needed, not which role does it"]


def test_outbound_signature_and_role_names_are_each_reported_once(tmp_path):
    from dkitchen import outbound
    problems = outbound.leaks(settings(tmp_path, SPLIT_CHINESE), "## 核查：总设计和总设计都看过", set())
    assert problems == ["line 1 opens with the 核查 signature",
                        "line 1 names the 总设计 role; say what was done or what is needed, not which role does it"]


def test_outbound_ascii_role_names_count_only_as_signatures(tmp_path):
    from dkitchen import outbound
    text = "Runs on a ThreadPoolExecutor; the designer of this API asked for a verifier step.\nOrchestrator config moves.\n"
    assert outbound.leaks(settings(tmp_path, SHARED), text, set()) == []
    assert outbound.leaks(settings(tmp_path, SPLIT_CHINESE), "用户 2026-11-18 定的规则保留。", set()) == []


def test_outbound_text_without_kitchen_internals_passes(tmp_path):
    from dkitchen import outbound
    text = "Fix the loader\n\nStatus: green in CI\nFixes #5, see org/code#12 and https://github.com/org/code/pull/3\n"
    assert outbound.leaks(settings(tmp_path, SHARED), text, {5}) == []
    assert outbound.leaks(settings(tmp_path, 'repo = "o/r"\n'), "Designer: #12", set()) == []


def open_pr(tmp_path, monkeypatch, text=SHARED, *extra, body="Fix the loader.\n", routes=()):
    from dkitchen import inbox, outbound
    (tmp_path / config.FILE).write_text(text, encoding="utf-8")
    loaded = config.read(tmp_path / config.FILE, tmp_path)  # config.load may be patched by an earlier call
    (tmp_path / "body.md").write_text(body, encoding="utf-8")
    calls = []
    gh_router(monkeypatch, [
        *routes,
        (("--paginate", "me/kitchen/issues/42/comments"), TICKET_WITH_PR),
        (("repos/me/kitchen/issues/42",), json.dumps({"body": "Goal"})),
        (("pr", "create"), "https://github.com/org/code/pull/45\n"),
        (("pr", "ready"), ""),
        (("issue", "create"), "https://github.com/org/code/issues/6\n"),
        (("issue", "comment", "42", "me/kitchen"), "https://github.com/me/kitchen/issues/42#issuecomment-2"),
    ], calls)
    monkeypatch.setattr(outbound, "pushed_branch", lambda: "fix-loader")
    monkeypatch.setattr(inbox, "current_session", lambda environ=None: ("codex", "019a-thread"))
    monkeypatch.setattr(config, "load", lambda cwd=None: loaded)
    code = ding.main(["pr", "42", "--title", "Fix the loader", "--body-file", str(tmp_path / "body.md"), *extra])
    return code, calls


def test_pr_opens_a_draft_and_records_it_on_the_ticket(tmp_path, monkeypatch, capsys):
    code, calls = open_pr(tmp_path, monkeypatch, SHARED, "--draft")
    assert code == 0
    create = next(call for call in calls if call[:3] == ("gh", "pr", "create"))
    assert ("--repo", "org/code") == create[3:5] and "--draft" in create and "fix-loader" in create
    comment = next(call for call in calls if call[:3] == ("gh", "issue", "comment"))[-1]
    assert comment.startswith("Status: in progress\n") and "\n\nPR: org/code#45\n\nCodex session: 019a-thread\n" in comment
    assert capsys.readouterr().out.strip() == "https://github.com/org/code/pull/45"


def test_shared_pr_ready_for_review_needs_approval(tmp_path, monkeypatch, capsys):
    code, calls = open_pr(tmp_path, monkeypatch, SHARED)
    assert code == 1 and "needs the user's approval" in capsys.readouterr().err
    assert not any(call[:3] == ("gh", "pr", "create") for call in calls)


def test_user_decision_on_the_ticket_approves_a_ready_pr(tmp_path, monkeypatch):
    approval = "https://github.com/me/kitchen/issues/42#issuecomment-99"
    decision = (("issues/comments/99",), json.dumps({"body": "Orchestrator: user decision\nOpen it for review."}))
    code, calls = open_pr(tmp_path, monkeypatch, SHARED, "--approval", approval, routes=[decision])
    assert code == 0
    assert "--draft" not in next(call for call in calls if call[:3] == ("gh", "pr", "create"))


@pytest.mark.parametrize(("url", "body", "found"), [
    ("https://github.com/me/kitchen/issues/41#issuecomment-99", "Orchestrator: user decision", "not a user decision on #42"),
    ("https://github.com/me/kitchen/issues/42#issuecomment-99", "Designer: I think so", "not a user decision on #42"),
    ("https://github.com/org/code/issues/42#issuecomment-99", "Orchestrator: user decision", "in the kitchen repo"),
    ("https://example.com/x", "", "must link an issue comment"),
])
def test_approval_must_be_a_user_decision_on_the_ticket(tmp_path, monkeypatch, capsys, url, body, found):
    route = (("issues/comments/99",), json.dumps({"body": body}))
    code, calls = open_pr(tmp_path, monkeypatch, SHARED, "--approval", url, routes=[route])
    assert code == 1 and found in capsys.readouterr().err
    assert not any(call[:3] == ("gh", "pr", "create") for call in calls)


def test_pr_with_kitchen_internals_posts_nothing(tmp_path, monkeypatch, capsys):
    code, calls = open_pr(tmp_path, monkeypatch, SHARED, "--draft", body="Designer: done\nSee #42\n")
    err = capsys.readouterr().err
    assert code == 1 and "carries kitchen internals" in err and "bare #42" in err
    assert not any(call[:3] in {("gh", "pr", "create"), ("gh", "issue", "comment")} for call in calls)


SPLIT_REVIEW = 'repo = "me/kitchen"\ncode = "org/code"\n[merge]\nreview_check = "review"\n'
REVIEW_HEAD = "abcdef0123456789"


def split_review(tmp_path, monkeypatch, body, *, ticket=None, pr=7):
    loaded = settings(tmp_path, SPLIT_REVIEW)
    (tmp_path / "review.md").write_text(body, encoding="utf-8")
    calls = []
    gh_router(monkeypatch, [
        (("pr", "view"), json.dumps({"headRefOid": REVIEW_HEAD})),
        (("--paginate", "me/kitchen/issues/42/comments"), TICKET_WITH_PR),
        (("repos/me/kitchen/issues/42",), json.dumps({"body": "Goal"})),
        (("issues/7/comments",), json.dumps({"html_url": "https://github.com/org/code/pull/7#issuecomment-1"})),
        (("statuses",), "{}"),
    ], calls)
    args = SimpleNamespace(pr=pr, sha=REVIEW_HEAD[:8], verdict="pass", ticket=ticket, body_file=tmp_path / "review.md")
    return orchestrate.review(args, loaded), calls


def test_review_with_kitchen_internals_posts_nothing_and_sets_no_status(tmp_path, monkeypatch, capsys):
    code, calls = split_review(tmp_path, monkeypatch, "Verifier: the change holds\nSee #42\n")
    err = capsys.readouterr().err
    assert code == 1 and "carries kitchen internals" in err and "bare #42" in err and "opens with the Verifier signature" in err
    assert not any("issues/7/comments" in " ".join(call) or "statuses" in " ".join(call) for call in calls)


def test_review_without_kitchen_internals_posts_as_before(tmp_path, monkeypatch, capsys):
    code, calls = split_review(tmp_path, monkeypatch, "The loader keeps its rows.\n")
    assert code == 0
    comment = next(call for call in calls if "issues/7/comments" in " ".join(call))
    assert comment[-1].startswith(f"body=Reviewed {REVIEW_HEAD[:8]}: pass\n\nThe loader keeps its rows.")
    assert any(f"statuses/{REVIEW_HEAD}" in " ".join(call) for call in calls)


def test_review_may_name_a_code_issue_the_ticket_records(tmp_path, monkeypatch, capsys):
    code, calls = split_review(tmp_path, monkeypatch, "Fixes the loader bug in #5.\n", ticket=42)
    assert code == 0, capsys.readouterr().err
    assert any("issues/7/comments" in " ".join(call) for call in calls)
    code, calls = split_review(tmp_path, monkeypatch, "Fixes the loader bug in #6.\n", ticket=42)
    assert code == 1 and "bare #6" in capsys.readouterr().err
    assert not any("issues/7/comments" in " ".join(call) for call in calls)


def test_review_ticket_must_name_the_pr(tmp_path, monkeypatch, capsys):
    code, calls = split_review(tmp_path, monkeypatch, "Fixes the loader bug in #5.\n", ticket=42, pr=8)
    assert code == 1 and "no PR line for org/code#8" in capsys.readouterr().err
    assert not any("comments" in call[-1] and "body=" in call[-1] or "statuses" in " ".join(call) for call in calls)


def test_review_in_a_single_repo_kitchen_is_not_checked(tmp_path, monkeypatch):
    loaded = settings(tmp_path, 'repo = "o/r"\n[merge]\nreview_check = "review"\n')
    (tmp_path / "review.md").write_text("Verifier: see #42\n", encoding="utf-8")
    calls = []
    gh_router(monkeypatch, [(("pr", "view"), json.dumps({"headRefOid": REVIEW_HEAD})),
                            (("issues/7/comments",), json.dumps({"html_url": "https://x"})), (("statuses",), "{}")], calls)
    args = SimpleNamespace(pr=7, sha=REVIEW_HEAD[:8], verdict="pass", ticket=None, body_file=tmp_path / "review.md")
    assert orchestrate.review(args, loaded) == 0


def test_pr_ready_marks_only_the_tickets_own_pr(tmp_path, monkeypatch, capsys):
    from dkitchen import outbound
    loaded = settings(tmp_path, 'repo = "me/kitchen"\ncode = "org/code"\n')
    calls = []
    gh_router(monkeypatch, [(("--paginate",), TICKET_WITH_PR), (("repos/me/kitchen/issues/42",), json.dumps({"body": ""})),
                            (("pr", "ready", "7"), "")], calls)
    args = SimpleNamespace(ticket=42, ready=7, approval=None, sender="Orchestrator")
    assert outbound.pr(args, loaded) == 0
    assert ("gh", "pr", "ready", "7", "--repo", "org/code") in calls
    assert outbound.pr(SimpleNamespace(ticket=42, ready=8, approval=None, sender="Orchestrator"), loaded) == 1
    assert "no PR line for org/code#8" in capsys.readouterr().err


def test_code_issue_needs_approval_when_shared_and_is_signed_by_its_role(tmp_path, monkeypatch, capsys):
    from dkitchen import outbound
    loaded = settings(tmp_path, SHARED)
    (tmp_path / "issue.md").write_text("The loader drops rows.\n", encoding="utf-8")
    calls = []
    gh_router(monkeypatch, [
        (("issues/comments/99",), json.dumps({"body": "Designer: user decision\nFile it."})),
        (("--paginate",), TICKET_WITH_PR), (("repos/me/kitchen/issues/42",), json.dumps({"body": ""})),
        (("issue", "create", "org/code"), "https://github.com/org/code/issues/6\n"),
        (("issue", "comment", "42"), "https://github.com/me/kitchen/issues/42#issuecomment-3"),
    ], calls)
    args = SimpleNamespace(ticket=42, title="Loader drops rows", body_file=tmp_path / "issue.md", approval=None,
                           sender="Designer")
    assert outbound.code_issue(args, loaded) == 1
    assert "needs the user's approval" in capsys.readouterr().err
    args.approval = "https://github.com/me/kitchen/issues/42#issuecomment-99"
    assert outbound.code_issue(args, loaded) == 0
    comment = next(call for call in calls if call[:3] == ("gh", "issue", "comment"))[-1]
    assert comment == ("Designer: https://github.com/org/code/issues/6\nCode issue: org/code#6\n"
                       "Approval: https://github.com/me/kitchen/issues/42#issuecomment-99\n")


def test_a_user_decision_approves_one_code_issue(tmp_path, monkeypatch, capsys):
    from dkitchen import outbound
    loaded = settings(tmp_path, SHARED)
    (tmp_path / "issue.md").write_text("The loader drops rows.\n", encoding="utf-8")
    approval = "https://github.com/me/kitchen/issues/42#issuecomment-99"
    spent = json.dumps([[{"body": f"Designer: https://github.com/org/code/issues/6\nCode issue: org/code#6\n"
                                  f"Approval: {approval}\n"}]])
    calls = []
    gh_router(monkeypatch, [
        (("issues/comments/99",), json.dumps({"body": "Designer: user decision\nFile it."})),
        (("--paginate",), spent), (("repos/me/kitchen/issues/42",), json.dumps({"body": ""})),
    ], calls)
    args = SimpleNamespace(ticket=42, title="Loader drops rows", body_file=tmp_path / "issue.md", approval=approval,
                           sender="Designer")
    assert outbound.code_issue(args, loaded) == 1
    assert "already approved a code issue" in capsys.readouterr().err
    assert not any(call[:3] == ("gh", "issue", "create") for call in calls)


def test_pr_cli_takes_one_shape(tmp_path, capsys):
    with pytest.raises(SystemExit):
        ding.main(["pr", "42", "--title", "x"])
    with pytest.raises(SystemExit):
        ding.main(["pr", "42", "--ready", "7", "--title", "x", "--body-file", str(tmp_path / "b.md")])
    assert "pr takes" in capsys.readouterr().err


# Watching a kitchen kept in its own repo

SPLIT = 'repo = "me/kitchen"\ncode = "org/code"\n'
SINCE = "2026-11-16T08:00:00Z"


def fake_watch_github(monkeypatch, routes):
    """Fake watch.gh: the first route whose fragments all appear in the path answers it; unknown paths are empty."""
    asked = []

    def gh(path):
        asked.append(path)
        for fragments, answer in routes:
            if all(fragment in path for fragment in fragments):
                return answer
        return []
    monkeypatch.setattr(watch, "gh", gh)
    monkeypatch.setattr(watch, "VIEWER", ["me"])
    return asked


def code_comment(number, body, *, login="me", created=SINCE, repo="me/kitchen", pull=False):
    target = {"pull_request_url": f"https://api.github.com/repos/{repo}/pulls/{number}"} if pull else {
        "issue_url": f"https://api.github.com/repos/{repo}/issues/{number}"}
    return {**target, "body": body, "user": {"login": login}, "created_at": created, "updated_at": created,
            "html_url": f"https://github.com/{repo}/issues/{number}#issuecomment-1", "id": 1}


def test_a_pr_line_on_a_ticket_tells_the_orchestrator_a_pr_opened(tmp_path, monkeypatch):
    loaded = settings(tmp_path, SPLIT)
    pr_line = code_comment(42, "Status: in progress\nWaiting on: none\n\nPR: org/code#45\n\nCodex session: t")
    fake_watch_github(monkeypatch, [(("me/kitchen/issues/comments",), [pr_line])])
    lines = [line for _, line, wakes in watch.collect(loaded, "me/kitchen", SINCE, SINCE, set(), set()) if wakes]
    assert lines == ["PR org/code#45 opened, recorded on #42 https://github.com/me/kitchen/issues/42#issuecomment-1"]


def test_outside_comments_on_the_kitchens_own_code_repo_work_wake_the_orchestrator(tmp_path, monkeypatch):
    loaded = settings(tmp_path, SPLIT)
    fake_watch_github(monkeypatch, [
        (("org/code/issues/comments",), [code_comment(45, "Please split this.", login="alice", repo="org/code"),
                                         code_comment(45, "Done.", repo="org/code"),
                                         code_comment(46, "Not ours.", login="alice", repo="org/code")]),
        (("org/code/pulls/comments",), [code_comment(45, "nit: name", login="bob", repo="org/code", pull=True)]),
        (("org/code/issues/45",), {"user": {"login": "me"}}),
        (("org/code/issues/46",), {"user": {"login": "carol"}}),
    ])
    lines = [line for _, line, wakes in watch.collect(loaded, "me/kitchen", SINCE, SINCE, set(), set()) if wakes]
    assert [line.split(":")[0] for line in lines] == ["org/code#45 code repo comment by @alice",
                                                       "org/code#45 code repo comment by @bob"]
    assert not any("User" in line for line in lines)


def test_a_single_repo_kitchen_does_not_read_a_code_repo(tmp_path, monkeypatch):
    asked = fake_watch_github(monkeypatch, [])
    watch.collect(settings(tmp_path, 'repo = "o/r"\n'), "o/r", SINCE, SINCE, set(), set())
    assert not any("pulls/comments" in path for path in asked)


def test_waits_name_code_repo_prs_and_finish_with_the_tickets_own(tmp_path, monkeypatch):
    loaded = settings(tmp_path, SPLIT)
    assert watch.named_prs("Verifier, PR org/code#45 and PR other/x#3", "org/code") == {45}
    fake_watch_github(monkeypatch, [
        (("org/code/pulls/45",), {"state": "closed", "merged_at": "x", "labels": []}),
        (("org/code/pulls/46",), {"state": "closed", "merged_at": "x", "labels": []}),
        (("me/kitchen/issues/42/comments",), [{"body": "PR: org/code#45"}]),
        (("me/kitchen/issues/42",), {"number": 42, "body": "Goal", "comments": 1}),
    ])
    roles, note = watch.finished_prs("Verifier (PR org/code#45)", 42, loaded, "me/kitchen", {})
    assert loaded.roles.verifier in roles and note == ""
    roles, note = watch.finished_prs("Verifier (PR org/code#46)", 42, loaded, "me/kitchen", {})
    assert roles == set() and note == "PR #46 merged"


def test_a_shared_code_repo_has_no_pr_readiness_waits(tmp_path):
    loaded = settings(tmp_path, SHARED + '[merge]\nreview_check = "review"\n')
    assert watch.pr_waits(loaded, "org/code", set()) == []


def test_stalled_drafts_in_a_split_kitchen_are_its_own_code_repo_drafts(tmp_path, monkeypatch):
    loaded = settings(tmp_path, SPLIT)
    old = "2026-01-01T00:00:00Z"
    draft = lambda number, login: {"number": number, "draft": True, "updated_at": old, "title": "t", "user": {"login": login},
                                   "html_url": f"https://github.com/org/code/pull/{number}"}
    asked = fake_watch_github(monkeypatch, [(("org/code/pulls?state=open",), [draft(1, "me"), draft(2, "alice")])])
    found = watch.stalled(loaded, "me/kitchen", tmp_path, 48, {1})
    assert [item["ref"] for item in found] == ["org/code#1"]
    assert watch.stalled_line(found[0]).startswith("PR org/code#1 stalled")
    assert not any("me/kitchen/pulls" in path for path in asked)


def test_board_covers_both_checkouts_of_a_split_kitchen(tmp_path, monkeypatch):
    from dkitchen import kitchens
    kitchen, code = split_pair(tmp_path)
    run_git(code, "worktree", "add", "-q", str(tmp_path / "wt"), "-b", "issue12")
    kitchens.write({"org/code": kitchens.Entry(kitchen=kitchen, code=code)})
    for where in (kitchen, tmp_path / "wt"):
        monkeypatch.chdir(where)
        assert set(ding.repository_roots()) == {kitchen, code, (tmp_path / "wt").resolve()}


# Dispatch and checks in a kitchen kept in its own repo

def linked_pair(tmp_path, kitchen_text=SPLIT):
    from dkitchen import kitchens
    kitchen, code = split_pair(tmp_path, kitchen_text)
    run_git(code, "worktree", "add", "-q", str(tmp_path / "wt"), "-b", "issue12")
    kitchens.write({"org/code": kitchens.Entry(kitchen=kitchen, code=code)})
    return kitchen, code, (tmp_path / "wt").resolve()


def recorded_server(monkeypatch, requests):
    from contextlib import contextmanager
    thread = "00000000-0000-4000-8000-0000000000ab"

    def call(method, params):
        requests.append((method, params))
        return {"thread/start": {"thread": {"id": thread}}, "thread/name/set": {},
                "turn/start": {"turn": {"id": "turn-1", "status": "inProgress"}}}[method]

    @contextmanager
    def server(path):
        yield call
    monkeypatch.setattr(ding, "app_server", server)


def test_new_gives_a_codex_executor_its_kitchen_in_developer_instructions(tmp_path, monkeypatch, capsys):
    kitchen, _, worktree = linked_pair(tmp_path)
    requests = []
    recorded_server(monkeypatch, requests)
    assert ding.main(["new", "--cwd", str(worktree), "--name", "Run", "--message", "Brief", "--socket", "/s"]) == 0
    start = requests[0][1]
    assert start["cwd"] == str(worktree)
    assert f"read {kitchen / 'AGENTS.md'} before anything else" in start["developerInstructions"]
    assert "Tickets are issues in me/kitchen" in start["developerInstructions"]
    assert requests[2][1]["input"][0]["text"] == "Brief"


def test_multi_repo_native_dispatch_and_unqualified_claim(tmp_path, monkeypatch):
    from dkitchen import inbox
    kitchen, _, worktree = linked_pair(tmp_path, MULTI)
    monkeypatch.chdir(kitchen)
    requests, posts = [], []
    recorded_server(monkeypatch, requests)
    monkeypatch.setattr(ding, "live_ticket_owners", lambda *a: [])
    assert ding.main(["new", "--via", "native", "--issue", "42", "--cwd", str(worktree),
                      "--name", "Run", "--message", "Brief", "--socket", "/s"]) == 0
    start = requests[0][1]
    assert start["cwd"] == str(worktree) and "org/code" in start["developerInstructions"]
    assert "ding claim me/kitchen#42" in requests[2][1]["input"][0]["text"]
    monkeypatch.chdir(worktree)
    monkeypatch.setattr(inbox, "current_session", lambda: ("codex", "019a-thread"))
    monkeypatch.setattr(ding, "dependency_note", lambda *a: None)
    monkeypatch.setattr(ding, "post_owner", lambda repo, number, body: posts.append((repo, number)))
    assert ding.main(["claim", "42"]) == 0
    assert ding.main(["claim", "org/code#42"]) == 1
    assert posts == [("me/kitchen", 42)]


def test_new_refuses_an_executor_outside_the_code_repo(tmp_path, monkeypatch, capsys):
    kitchen, _, _ = linked_pair(tmp_path)
    monkeypatch.setattr(ding, "app_server", lambda path: pytest.fail("must not connect"))
    assert ding.main(["new", "--cwd", str(kitchen), "--name", "Run", "--message", "Brief"]) == 1
    assert "is not a checkout of the code repo org/code" in capsys.readouterr().err


def test_new_prints_the_kitchen_pointer_for_a_claude_executor(tmp_path, capsys):
    kitchen, _, worktree = linked_pair(tmp_path)
    assert ding.main(["new", "--executor", "claude", "--cwd", str(worktree), "--message", "Brief"]) == 0
    captured = capsys.readouterr()
    assert captured.out.startswith("This session works for a dkitchen kitchen") and captured.out.endswith("\n\nBrief\n")
    assert "--add-dir" in captured.err


CHECKED = SPLIT + '[check]\nlibrary = ["src"]\nruff = false\nimports = false\n'


def test_check_runs_on_the_code_worktree_with_the_kitchens_rules(tmp_path, monkeypatch, capsys):
    from dkitchen import check
    kitchen, _, worktree = linked_pair(tmp_path, CHECKED)
    monkeypatch.chdir(worktree)
    (worktree / "src").mkdir()
    (worktree / "src/loader.py").write_text('"""Loads rows."""\n', encoding="utf-8")
    assert check.check(SimpleNamespace(base="HEAD", json=False), config.load(worktree)) == 0
    (worktree / "src/loader_issue12.py").write_text('"""Loads rows again."""\n', encoding="utf-8")
    assert check.check(SimpleNamespace(base="HEAD", json=False), config.load(worktree)) == 1
    assert f"rules in {kitchen / 'docs/agents/code.md'}" in capsys.readouterr().out
    assert check.module_map(SimpleNamespace(paths=[]), config.load(worktree)) == 0
    assert "src/loader.py: Loads rows." in capsys.readouterr().out


def test_check_refuses_to_run_outside_the_code_repo(tmp_path, capsys):
    from dkitchen import check
    kitchen, _, _ = linked_pair(tmp_path, CHECKED)
    assert check.check(SimpleNamespace(base="HEAD", json=False), config.load(kitchen)) == 2
    assert "is not a checkout of the code repo org/code" in capsys.readouterr().err


def test_check_refs_from_the_kitchen_read_the_code_repo(tmp_path, monkeypatch, capsys):
    kitchen, code, _ = linked_pair(tmp_path)
    monkeypatch.chdir(kitchen)
    assert refs.code_repository() == code
    assert refs.Source("main", None, code).read("README.md") == b"code\n"
    monkeypatch.chdir(code)
    assert refs.code_repository() is None


def test_check_refs_from_an_unlinked_kitchen_say_so(tmp_path, monkeypatch, capsys):
    kitchen, _ = split_pair(tmp_path)
    (tmp_path / "draft.md").write_text("Verifier: `README.md:1`\n", encoding="utf-8")
    monkeypatch.chdir(kitchen)
    assert ding.main(["check-refs", str(tmp_path / "draft.md"), "--offline"]) == 2
    assert "run `ding kitchen link`" in capsys.readouterr().err


def test_shared_pr_runs_the_checks_first(tmp_path, monkeypatch, capsys):
    from dkitchen import outbound
    ran = []
    monkeypatch.setattr(outbound, "checks_pass", lambda settings, base: ran.append(base) or False)
    code, calls = open_pr(tmp_path, monkeypatch, SHARED + '[check]\nlibrary = ["src"]\n', "--draft", "--base", "dev")
    assert code == 1 and ran == ["dev"] and "`ding check` did not pass" in capsys.readouterr().err
    assert not any(call[:3] == ("gh", "pr", "create") for call in calls)
    ran.clear()
    (tmp_path / "plain").mkdir()
    code, _ = open_pr(tmp_path / "plain", monkeypatch, SHARED, "--draft")
    assert code == 0 and ran == []


def test_shared_pr_runs_the_checks_when_only_the_code_repos_pyproject_has_the_table(tmp_path, monkeypatch, capsys):
    from dkitchen import kitchens, outbound
    code_root = tmp_path / "code"
    code_root.mkdir()
    (code_root / "pyproject.toml").write_text('[tool.dkitchen.check]\nlibrary = ["src"]\n', encoding="utf-8")
    monkeypatch.setattr(kitchens, "code_checkout", lambda settings, where=None: code_root)
    ran = []
    monkeypatch.setattr(outbound, "checks_pass", lambda settings, base: ran.append(base) or False)
    code, calls = open_pr(tmp_path, monkeypatch, SHARED, "--draft", "--base", "dev")
    assert code == 1 and ran == ["dev"] and "`ding check` did not pass" in capsys.readouterr().err
    assert not any(call[:3] == ("gh", "pr", "create") for call in calls)


@pytest.fixture
def waiting_board(tmp_path, monkeypatch):
    """A kitchen repo o/r with tickets #28 and #30 open; #30's executor waits on #28."""
    loaded = config.Config(root=tmp_path, repo="o/r")
    state = SimpleNamespace(config=loaded, comments={28: [], 30: []}, open=[28, 30], recent=[], events=[], calls=[])

    def post(number, status, waiting="none"):
        item = {"id": 1000 + sum(map(len, state.comments.values())),
                "issue_url": f"https://api.github.com/repos/o/r/issues/{number}",
                "body": executor(f"Status: {status}\nWaiting on: {waiting}\nKey numbers: 1\nNext: go"),
                "created_at": "2026-10-14T09:00:00Z", "updated_at": "2026-10-14T09:00:00Z"}
        item["html_url"] = f"https://github.com/o/r/issues/{number}#issuecomment-{item['id']}"
        state.comments[number].append(item)
        state.recent.append(item)

    def close(number, reason="completed"):
        state.open.remove(number)
        state.events.append({"id": 77, "event": "closed", "state_reason": reason, "created_at": "2026-10-14T09:00:00Z",
                             "issue": {"number": number, "html_url": f"https://github.com/o/r/issues/{number}"}})

    def gh(path):
        state.calls.append(path)
        if "/issues/comments?" in path:
            return state.recent if "page=1" in path else []
        if "/issues/events?" in path:
            return state.events if "page=1" in path else []
        if "/issues?state=open" in path:
            return [{"number": n, "comments": len(state.comments[n]), "labels": [], "updated_at": "2026-10-14T09:00:00Z"}
                    for n in state.open]
        if match := re.search(r"/issues/(\d+)/comments\?", path):
            return list(state.comments[int(match[1])])
        return []

    monkeypatch.setattr(watch, "gh", gh)
    state.post, state.close = post, close
    post(30, "in progress", "#28 for the schema")
    state.recent.clear()
    return state


SINCE = "2026-10-14T08:00:00Z"


def finished(waiting_board, reported=(), checked=None):
    return watch.finished_waits(waiting_board.config, "o/r", SINCE, set(reported),
                                set() if checked is None else checked, set())


def run_watch(waiting_board, state, monkeypatch, capsys):
    monkeypatch.setattr(config, "load", lambda: waiting_board.config)
    monkeypatch.setattr(watch.time, "sleep", lambda seconds: None)
    for name in ("stale", "unanswered_design", "unrouted_waits", "missing_waiters", "stalled"):
        monkeypatch.setattr(watch, name, lambda *args: [])
    monkeypatch.setattr(watch, "idle", lambda *args: ([], {}))
    assert ding.main(["watch", "--state", str(state), "--since", SINCE, "--interval", "0", "--settle", "0"]) == 0
    return capsys.readouterr().out


def test_a_done_status_on_the_awaited_ticket_wakes_with_one_event(waiting_board):
    waiting_board.post(28, "done")
    [(_, line, key)] = finished(waiting_board)
    assert line == ("#30 is waiting on #28, which just finished "
                    f"https://github.com/o/r/issues/28#issuecomment-{waiting_board.comments[28][0]['id']}")
    assert key == "30>28"


def test_closing_the_awaited_ticket_wakes_with_one_event(waiting_board):
    waiting_board.close(28)
    [(_, line, key)] = finished(waiting_board)
    assert line == "#30 is waiting on #28, which just finished https://github.com/o/r/issues/28" and key == "30>28"


def test_done_and_closed_together_are_one_event(waiting_board):
    waiting_board.post(28, "done")
    waiting_board.close(28)
    assert len(finished(waiting_board)) == 1


def test_a_reported_pair_does_not_fire_again(waiting_board):
    waiting_board.post(28, "done")
    assert finished(waiting_board, reported={"30>28"}) == []


def test_a_restarted_watch_does_not_repeat_a_saved_pair(waiting_board, tmp_path, monkeypatch, capsys):
    waiting_board.post(28, "done")
    state = tmp_path / "watch.json"
    out = run_watch(waiting_board, state, monkeypatch, capsys)
    assert out.count("#30 is waiting on #28, which just finished") == 1
    saved = json.loads(state.read_text())
    assert saved["wait_reported"] == ["30>28"]
    state.write_text(json.dumps({**saved, "since": SINCE, "seen": []}))
    assert "is waiting on" not in run_watch(waiting_board, state, monkeypatch, capsys)


def test_a_ticket_nobody_awaits_is_scanned_once(waiting_board):
    waiting_board.post(30, "done")
    checked = set()
    assert finished(waiting_board, checked=checked) == []
    waiting_board.calls.clear()
    assert finished(waiting_board, checked=checked) == []
    assert not any("/issues?state=open" in call for call in waiting_board.calls)


def test_a_waiter_whose_latest_status_no_longer_waits_gets_nothing(waiting_board):
    waiting_board.post(30, "in progress", "none")
    waiting_board.post(28, "done")
    assert finished(waiting_board) == []


def test_only_the_latest_executor_status_counts(waiting_board):
    waiting_board.post(30, "in progress", "none")
    waiting_board.comments[30].append({**waiting_board.comments[30][0], "id": 5, "body": "Designer: the ruling is #28"})
    waiting_board.post(28, "done")
    assert finished(waiting_board) == []


@pytest.mark.parametrize("waiting", ["the user", "PR #28", "o/code#28", "https://github.com/o/r/pull/28",
                                     "ticket 28", "none"])
def test_a_wait_that_names_no_ticket_gets_nothing(waiting_board, waiting):
    waiting_board.post(30, "in progress", waiting)
    waiting_board.post(28, "done")
    assert finished(waiting_board) == []


@pytest.mark.parametrize("waiting", ["等#28的结果", "#28的结果", "#28 的结果、GPU", "在等 #28", "等待（#28）完成"])
def test_a_ticket_next_to_cjk_text_is_found(waiting_board, waiting):
    waiting_board.post(30, "in progress", waiting)
    waiting_board.post(28, "done")
    assert [key for _, _, key in finished(waiting_board)] == ["30>28"]


@pytest.mark.parametrize("waiting", ["#280", "a#28", "等o/r#28的结果"])
def test_a_different_number_or_prefixed_ref_is_not_the_ticket(waiting_board, waiting):
    waiting_board.post(30, "in progress", waiting)
    waiting_board.post(28, "done")
    assert finished(waiting_board) == []


def test_a_localized_status_block_is_read_by_its_configured_names(waiting_board):
    waiting_board.config = settings(waiting_board.config.root, 'repo = "o/r"\n[status]\n'
                                    'fields = ["状态", "等待", "关键数字", "下一步"]\ndone = "完成"\nnone = "无"')

    def localized(number, state, waiting):
        waiting_board.post(number, "x")
        waiting_board.comments[number][-1]["body"] = executor(f"状态：{state}\n等待：{waiting}\n关键数字：1\n下一步：继续")

    localized(30, "进行中", "等#28的结果")
    localized(28, "完成", "无")
    assert [key for _, _, key in finished(waiting_board)] == ["30>28"]


def test_a_waiter_that_is_done_gets_nothing(waiting_board):
    waiting_board.post(30, "done", "#28")
    waiting_board.post(28, "done")
    assert finished(waiting_board) == []


def test_a_blocked_waiter_still_gets_the_event(waiting_board):
    waiting_board.post(30, "blocked", "#28")
    waiting_board.post(28, "done")
    assert [key for _, _, key in finished(waiting_board)] == ["30>28"]


@pytest.mark.parametrize("reason, wording", [("not_planned", "was closed as not planned"),
                                             ("duplicate", "was closed as a duplicate"),
                                             ("completed", "just finished")])
def test_the_close_reason_words_the_event(waiting_board, reason, wording):
    waiting_board.close(28, reason)
    [(_, line, _)] = finished(waiting_board)
    assert line == f"#30 is waiting on #28, which {wording} https://github.com/o/r/issues/28"


def test_a_done_status_wins_over_a_not_planned_close(waiting_board):
    waiting_board.post(28, "done")
    waiting_board.close(28, "not_planned")
    [(_, line, _)] = finished(waiting_board)
    assert "which just finished" in line


def test_a_paused_executor_gets_nothing(waiting_board):
    waiting_board.config = settings(waiting_board.config.root, 'repo = "o/r"\n[status]\npaused = "paused"')
    waiting_board.post(30, "paused", "#28")
    waiting_board.post(28, "done")
    assert finished(waiting_board) == []


def test_a_ticket_waiting_on_itself_gets_nothing(waiting_board):
    waiting_board.post(30, "in progress", "#30")
    waiting_board.close(30)
    assert finished(waiting_board) == []


def test_two_waiters_each_get_one_event(waiting_board):
    waiting_board.comments[31], waiting_board.open = [], [*waiting_board.open, 31]
    waiting_board.post(31, "blocked", "#28 and #30")
    waiting_board.post(28, "done")
    assert sorted(key for _, _, key in finished(waiting_board)) == ["30>28", "31>28"]


def test_a_split_kitchen_reads_ticket_numbers_from_the_kitchen_repo(waiting_board):
    waiting_board.config = config.Config(root=waiting_board.config.root, repo="o/r", code="o/code")
    waiting_board.post(30, "in progress", "#28, then PR o/code#5")
    waiting_board.post(28, "done")
    assert [key for _, _, key in finished(waiting_board)] == ["30>28"]
    assert all("o/code" not in call for call in waiting_board.calls)


def test_the_comment_and_event_listings_are_fetched_once_per_poll(waiting_board):
    waiting_board.post(28, "done")
    token = watch.RECENT.set({})
    try:
        watch.collect(waiting_board.config, "o/r", SINCE, SINCE, set(), set())
        assert len(finished(waiting_board)) == 1
    finally:
        watch.RECENT.reset(token)
    assert len([call for call in waiting_board.calls
                if "/issues/comments?" in call or "/issues/events?" in call]) == 2


THREAD = "00000000-0000-4000-8000-000000000001"
T0 = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc).timestamp()


class Stop(Exception):
    pass


def stop_at_remote_poll(*args, **kwargs):
    raise Stop


def stop_sleeping(seconds):
    raise Stop


@pytest.fixture
def jobs(tmp_path, monkeypatch):
    """A temp run registry with a fake clock; ticket #26 is owned by THREAD, and nothing reaches GitHub."""
    from contextlib import ExitStack
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    monkeypatch.chdir(tmp_path)
    asks = []
    monkeypatch.setattr(ding, "issue_map", lambda repo=None, raise_errors=False: asks.append(repo) or {THREAD: {26}})
    state = SimpleNamespace(config=config.Config(root=tmp_path, repo="o/r"), clock=T0, asks=asks, tmp=tmp_path,
                            stack=ExitStack())

    def move(path, updated, run="running"):
        moment = datetime.fromtimestamp(state.clock + updated, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        path.write_text(json.dumps({"schema": "progress-v1", "state": run, "stage": "answer",
                                    "current": {"name": "answer", "done": 137, "total": 500},
                                    "updated": {"utc": moment}}))

    def start(name="train", progress=True, expect_hours=None):
        path = tmp_path / name / "progress.json"
        if progress:
            path.parent.mkdir(exist_ok=True)
            move(path, 0)
        run_id = state.stack.enter_context(ding.registered_run(
            THREAD, tmp_path / f"{name}.jsonl", path if progress else None, expect_hours))
        registry = ding.run_registry()
        rows = [json.loads(line) for line in registry.read_text().splitlines()]
        rows[-1]["started_ns"] = int(state.clock * 1e9)
        registry.write_text("".join(json.dumps(row) + "\n" for row in rows))
        return run_id, path

    def watching(**options):
        return config.Config(root=tmp_path, repo="o/r", watch=config.Watch(**options))

    state.start, state.move = start, move
    state.stalls = lambda reported=(), **options: watch.stalled_jobs(
        watching(**options) if options else state.config, "o/r", ding.registered_runs(), set(reported), state.clock)
    state.overruns = lambda reported=(), **options: watch.overrun_jobs(
        watching(**options) if options else state.config, "o/r", ding.registered_runs(), set(reported), state.clock)
    yield state
    state.stack.close()


def test_another_projects_stalled_or_overrun_job_gives_no_event(jobs, monkeypatch):
    other = jobs.tmp / "other"
    subprocess.run(["git", "init", "-q", str(other)], check=True)
    monkeypatch.chdir(other)
    jobs.start(expect_hours=1)
    jobs.clock += 2 * 3600
    assert jobs.stalls() == [] and jobs.overruns() == [] and jobs.asks == []


def test_a_stalled_job_gives_one_event_naming_ticket_and_last_progress(jobs):
    jobs.start()
    jobs.clock += 31 * 60
    [(_, line, key)] = jobs.stalls()
    assert line.startswith("#26: job train/progress.json has made no progress for 31 minutes")
    assert "answer 137/500" in line
    assert jobs.stalls({key}) == []


def test_a_job_stale_for_less_than_the_threshold_gives_no_stall(jobs):
    jobs.start()
    jobs.clock += 29 * 60
    assert jobs.stalls() == []
    assert jobs.asks == []


def test_progress_resuming_then_stalling_again_is_a_new_stall(jobs):
    _, path = jobs.start()
    jobs.clock += 31 * 60
    [(_, _, first)] = jobs.stalls()
    jobs.move(path, 0)
    assert jobs.stalls({first}) == []
    jobs.clock += 31 * 60
    [(_, _, second)] = jobs.stalls({first})
    assert second != first


def test_stale_minutes_zero_disables_the_stall_event(jobs):
    jobs.start()
    jobs.clock += 5 * 3600
    assert jobs.stalls(stale_minutes=0) == []
    assert len(jobs.stalls()) == 1


def test_a_task_without_progress_gives_no_stall_event(jobs):
    jobs.start(progress=False)
    jobs.clock += 5 * 3600
    assert jobs.stalls() == []


def test_a_finished_progress_file_or_an_ended_run_gives_no_stall(jobs):
    _, path = jobs.start()
    jobs.start("other")
    jobs.clock += 2 * 3600
    jobs.move(path, -2 * 3600, run="done")
    [(_, line, _)] = jobs.stalls()
    assert "other/progress.json" in line
    jobs.stack.close()
    assert jobs.stalls() == []


def test_a_failed_ticket_lookup_reports_nothing_and_the_next_poll_retries(jobs, monkeypatch, capsys):
    jobs.start(expect_hours=1)
    jobs.clock += 2 * 3600

    def fail(repo=None, raise_errors=False):
        raise OSError("gh down")

    monkeypatch.setattr(ding, "issue_map", fail)
    assert jobs.stalls() == [] and jobs.overruns() == []
    assert "ticket lookup failed" in capsys.readouterr().err
    monkeypatch.setattr(ding, "issue_map", lambda repo=None, raise_errors=False: {THREAD: {26}})
    assert len(jobs.stalls()) == 1 and len(jobs.overruns()) == 1


def test_issue_map_raises_on_a_gh_failure_only_when_asked(monkeypatch, capsys):
    def fail(path):
        raise OSError("gh down")

    monkeypatch.setattr(ding, "gh_records", fail)
    assert ding.issue_map("o/r") == {}
    assert "issue lookup failed" in capsys.readouterr().err
    with pytest.raises(OSError):
        ding.issue_map("o/r", raise_errors=True)


@pytest.mark.parametrize("updated", [None, "not a time", 5])
def test_a_running_file_without_a_usable_update_time_ages_by_its_mtime(jobs, updated):
    _, path = jobs.start()
    data = json.loads(path.read_text())
    if updated is None:
        del data["updated"]
    else:
        data["updated"] = {"utc": updated}
    path.write_text(json.dumps(data))
    os.utime(path, (jobs.clock, jobs.clock))
    assert jobs.stalls() == []
    jobs.clock += 31 * 60
    [(_, line, key)] = jobs.stalls()
    assert "no progress for 31 minutes" in line
    assert jobs.stalls({key}) == []


def test_a_running_file_whose_process_is_gone_gives_no_stall_or_overrun(jobs):
    jobs.start(expect_hours=1)
    jobs.clock += 5 * 3600
    jobs.stack.close()
    assert jobs.stalls() == [] and jobs.overruns() == []


def test_a_job_over_one_and_a_half_times_its_estimate_gives_one_overrun_event(jobs):
    jobs.start(expect_hours=2)
    jobs.clock += 2.9 * 3600
    assert jobs.overruns() == []
    jobs.clock += 0.2 * 3600
    [(_, line, key)] = jobs.overruns()
    assert line.startswith("#26: job train/progress.json has run 3.1 hours against its estimate of 2")
    assert "answer 137/500" in line
    assert jobs.overruns({key}) == []


def test_overrun_factor_is_configurable_and_zero_disables(jobs):
    jobs.start(expect_hours=2)
    jobs.clock += 2.5 * 3600
    assert len(jobs.overruns(overrun_factor=1.2)) == 1
    assert jobs.overruns(overrun_factor=0) == []


def test_a_run_without_an_estimate_or_already_ended_gives_no_overrun(jobs):
    jobs.start("plain")
    jobs.start("done", expect_hours=1)
    jobs.clock += 10 * 3600
    assert [line for _, line, _ in jobs.overruns() if "done" in line]
    jobs.stack.close()
    assert jobs.overruns() == []


def test_the_watch_reports_each_job_once_and_not_again_after_a_restart(jobs, monkeypatch, capsys):
    _, path = jobs.start(expect_hours=1)
    jobs.clock += 2 * 3600
    jobs.move(path, -2 * 3600)
    monkeypatch.setattr(config, "load", lambda: jobs.config)
    monkeypatch.setattr(watch.time, "time", lambda: jobs.clock)
    monkeypatch.setattr(watch, "collect", lambda *args, **kwargs: [])
    monkeypatch.setattr(watch, "pr_wakes", lambda *args: ([], {}))
    monkeypatch.setattr(watch, "idle", lambda *args: ([], {}))
    for name in ("stale", "unanswered_design", "unrouted_waits", "missing_waiters", "stalled", "finished_waits"):
        monkeypatch.setattr(watch, name, lambda *args: [])
    state = jobs.tmp / "watch.json"
    arguments = ["watch", "--state", str(state), "--interval", "0", "--settle", "0"]

    assert ding.main(arguments) == 0
    out = capsys.readouterr().out
    assert out.count("has made no progress") == 1 and out.count("against its estimate") == 1
    saved = json.loads(state.read_text())
    assert len(saved["job_stall_reported"]) == 1 and len(saved["job_overrun_reported"]) == 1

    monkeypatch.setattr(watch.time, "sleep", stop_sleeping)
    with pytest.raises(Stop):
        ding.main(arguments)
    assert "no progress" not in capsys.readouterr().out
    assert len(jobs.asks) == 1


def test_wake_alerts_reach_only_the_local_orchestrator_once_per_run(tmp_path, monkeypatch, capsys):
    from uuid import uuid4

    cfg = settings(tmp_path, CHINESE)
    monkeypatch.setattr(config, "load", lambda: cfg)
    monkeypatch.setattr(watch, "collect", stop_at_remote_poll)
    state = watch.default_state(cfg.repo)
    state.parent.mkdir(parents=True, exist_ok=True)
    cursor = {"since": "2026-11-01T12:00:00Z", "labels_since": "2026-11-01T12:01:00Z",
              "seen": {"previous": "2026-11-01T12:00:00Z"}}
    state.write_text(json.dumps(cursor))
    run, other, skipped = (str(uuid4()) for _ in range(3))
    watch.record_wake_alert(cfg.repo, 42, run, 7)
    watch.record_wake_alert("other/project", 42, other, 7)
    watch.record_wake_alert(cfg.repo, 43, skipped, 0)
    with pytest.raises(Stop):
        ding.main(["watch", "--for", cfg.roles.designer])
    args = ["watch", "--skip-issue", "43"]
    with state.with_suffix(".lock").open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert ding.main(args) == 3
    assert ding.main(args) == 0
    out = capsys.readouterr().out
    assert all(text in out for text in ("#42", "Orca", "exit 7", "ding status"))
    assert out.count(run) == 1 and other not in out and skipped not in out
    assert cursor.items() <= json.loads(state.read_text()).items()
    with pytest.raises(Stop):
        ding.main([*args, "--for", cfg.roles.orchestrator])
    another = str(uuid4())
    watch.record_wake_alert(cfg.repo, 42, another, 0, reason="runtime_changed")
    assert ding.main(["watch"]) == 0
    out = capsys.readouterr().out
    assert skipped in out and another in out and run not in out and other not in out
    assert "runtime changed" in out


def test_a_role_watch_never_checks_jobs(jobs, monkeypatch):
    seen = []
    monkeypatch.setattr(watch, "stalled_jobs", lambda *args: seen.append(1) or [])
    monkeypatch.setattr(watch, "overrun_jobs", lambda *args: seen.append(1) or [])
    monkeypatch.setattr(watch, "collect", lambda *args, **kwargs: [])
    monkeypatch.setattr(watch, "pr_wakes", lambda *args: ([], {}))
    monkeypatch.setattr(config, "load", lambda: jobs.config)
    monkeypatch.setattr(watch.time, "sleep", stop_sleeping)
    with pytest.raises(Stop):
        ding.main(["watch", "--for", "Designer", "--state", str(jobs.tmp / "role.json"), "--interval", "0"])
    assert seen == []


def test_the_estimate_is_recorded_in_the_registry_and_must_be_positive(jobs):
    jobs.start(expect_hours=1.5)
    assert [run["expect_hours"] for run in ding.registered_runs()] == [1.5]
    with pytest.raises(SystemExit):
        ding.main(["launch", "x", "--expect-hours", "0", "--", "true"])


CLOSE_OK = "OK to close"


@pytest.fixture
def closing(tmp_path, monkeypatch):
    """A kitchen repo o/r with `[status] close_ok` set and open tickets #40 and #41; comments are posted by hand."""
    loaded = config.Config(root=tmp_path, repo="o/r", status=config.Status(close_ok=CLOSE_OK))
    state = SimpleNamespace(config=loaded, comments={40: [], 41: []}, open=[40, 41], recent=[], calls=[], pulls=set())

    def post(number, body, at="2026-10-14T09:00:00Z"):
        item = {"id": 5000 + sum(map(len, state.comments.values())), "body": body, "created_at": at, "updated_at": at,
                "issue_url": f"https://api.github.com/repos/o/r/issues/{number}"}
        item["html_url"] = f"https://github.com/o/r/issues/{number}#issuecomment-{item['id']}"
        state.comments[number].append(item)
        state.recent.append(item)
        return item

    def gh(path):
        state.calls.append(path)
        if "/issues/comments?" in path:
            return state.recent if "page=1" in path else []
        if "/issues/events?" in path:
            return []
        if "/issues?state=open" in path:
            return [{"number": n, "comments": len(state.comments[n]), "labels": [], "updated_at": "2026-10-14T09:00:00Z"}
                    for n in state.open]
        if match := re.search(r"/issues/(\d+)/comments\?", path):
            return list(state.comments[int(match[1])])
        if match := re.fullmatch(r"repos/o/r/issues/(\d+)", path):
            number = int(match[1])
            return {"number": number, "state": "open" if number in state.open else "closed",
                    "comments": len(state.comments[number]), "body": "",
                    **({"pull_request": {}} if number in state.pulls else {})}
        return []

    monkeypatch.setattr(watch, "gh", gh)
    state.post = post
    return state


def closable(state, reported=(), checked=None):
    return watch.closable_tickets(state.config, "o/r", SINCE, set(reported), set() if checked is None else checked, set())


def test_close_ok_is_off_by_default_and_must_be_one_line(tmp_path):
    assert settings(tmp_path).status.close_ok is None
    assert settings(tmp_path, f'[status]\nclose_ok = " {CLOSE_OK} "\n').status.close_ok == CLOSE_OK
    for value in ('""', '"a\\nb"', "3"):
        with pytest.raises(ValueError, match=r"\[status\] close_ok must be one nonempty line"):
            settings(tmp_path, f"[status]\nclose_ok = {value}\n")


def test_a_designer_comment_with_the_phrase_wakes_once_with_its_link(closing):
    item = closing.post(40, f"Designer: accepted. {CLOSE_OK}.")
    [(_, line, key)] = closable(closing)
    assert line == f"#40 is ready to close: the designer wrote {CLOSE_OK!r} {item['html_url']}"
    assert key == str(item["id"])
    calls = len(closing.calls)
    assert closable(closing, reported={key}) == []
    assert len(closing.calls) == calls + 1  # the comment listing is shared with the poll; no ticket read for a reported one


def test_only_the_designers_comments_count(closing):
    closing.post(40, executor(f"Status: done\nWaiting on: none\nKey numbers: 1\nNext: {CLOSE_OK}"))
    closing.post(40, f"User: {CLOSE_OK}")
    closing.post(41, f"Verifier: {CLOSE_OK}")
    closing.post(41, f"I think we can say: {CLOSE_OK}")
    assert closable(closing) == []
    assert [call for call in closing.calls if re.fullmatch(r"repos/o/r/issues/\d+", call)] == []


def test_a_later_designer_comment_without_the_phrase_withdraws_it(closing):
    closing.post(40, f"Designer: {CLOSE_OK}", at="2026-10-14T09:00:00Z")
    closing.post(40, "Designer: one more check first", at="2026-10-14T10:00:00Z")
    assert closable(closing) == []


def test_a_closed_ticket_or_a_pr_is_not_reported_and_not_read_again(closing):
    closing.open.remove(40)
    closing.pulls.add(41)
    closing.post(40, f"Designer: {CLOSE_OK}")
    closing.post(41, f"Designer: {CLOSE_OK}")
    checked = set()
    assert closable(closing, checked=checked) == []
    assert len(checked) == 2
    before = len(closing.calls)
    assert closable(closing, checked=checked) == []
    assert not any(re.fullmatch(r"repos/o/r/issues/\d+", call) for call in closing.calls[before:])


def test_without_the_setting_nothing_is_read(closing):
    from dataclasses import replace
    closing.post(40, f"Designer: {CLOSE_OK}")
    closing.config = replace(closing.config, status=config.Status())
    assert closable(closing) == [] and closing.calls == []


def test_the_phrase_matches_in_the_designers_own_words_and_width(tmp_path, monkeypatch):
    loaded = settings(tmp_path, CHINESE.replace('none = "无"', 'none = "无"\nclose_ok = "总编排可以关票"'))
    assert watch.clears_ticket("总设计：验收通过，总编排可以关票。", loaded)
    assert not watch.clears_ticket("总编排：总编排可以关票", loaded)
    assert not watch.clears_ticket("总设计：验收通过", loaded)


def test_the_orchestrator_watch_reports_a_cleared_ticket_once_across_restarts(closing, tmp_path, monkeypatch, capsys):
    closing.post(40, f"Designer: accepted. {CLOSE_OK}")
    closing.post(41, executor("Status: blocked\nWaiting on: User\nKey numbers: 1\nNext: wait"))  # wakes every run
    state = tmp_path / "watch.json"
    out = run_watch(closing, state, monkeypatch, capsys)
    assert out.count("#40 is ready to close") == 1
    saved = json.loads(state.read_text())
    assert len(saved["close_reported"]) == 1
    state.write_text(json.dumps({**saved, "since": SINCE, "seen": []}))
    assert "ready to close" not in run_watch(closing, state, monkeypatch, capsys)


def test_a_role_watch_never_checks_for_cleared_tickets(closing, monkeypatch, tmp_path):
    closing.post(40, f"Designer: {CLOSE_OK}")
    monkeypatch.setattr(config, "load", lambda: closing.config)
    monkeypatch.setattr(watch, "closable_tickets", lambda *args: pytest.fail("--for must not check"))
    monkeypatch.setattr(watch, "pr_wakes", lambda *args: ([], {}))
    monkeypatch.setattr(watch, "collect", lambda *args, **kwargs: [(watch.now(), "fixture", True)])
    assert ding.main(["watch", "--for", "Designer", "--state", str(tmp_path / "role.json"),
                      "--since", SINCE, "--settle", "0"]) == 0


WAITING_BARE = executor("Status: waiting on design\nWaiting on: a ruling\nKey numbers: 1\nNext: wait")


def test_the_backstop_skips_a_ticket_the_designer_cleared_before_the_executor_asked(closing):
    closing.post(40, f"Designer: accepted. {CLOSE_OK}", at="2026-10-14T08:00:00Z")
    closing.post(40, WAITING_BARE, at="2026-10-14T09:00:00Z")
    closing.post(41, "Designer: accepted", at="2026-10-14T08:00:00Z")
    closing.post(41, WAITING_BARE, at="2026-10-14T09:00:00Z")
    assert [item[1].split()[0] for item in watch.unanswered_design(closing.config, "o/r", set(), set())] == ["#41"]


def test_the_backstop_still_reports_a_ticket_that_names_the_designer_after_clearing(closing):
    closing.post(40, f"Designer: accepted. {CLOSE_OK}", at="2026-10-14T08:00:00Z")
    closing.post(40, executor("Status: waiting on design\nWaiting on: Designer\nKey numbers: 1\nNext: wait"))
    assert len(watch.unanswered_design(closing.config, "o/r", set(), set())) == 1


def test_the_backstop_without_the_setting_reports_it_and_reads_no_extra(closing):
    from dataclasses import replace
    closing.post(40, f"Designer: accepted. {CLOSE_OK}", at="2026-10-14T08:00:00Z")
    closing.post(40, WAITING_BARE, at="2026-10-14T09:00:00Z")
    config_off = replace(closing.config, status=config.Status())
    assert len(watch.unanswered_design(config_off, "o/r", set(), set())) == 1


def test_a_cleared_ticket_does_not_wake_the_designers_watch_for_a_bare_waiting_on_design(closing):
    closing.post(40, f"Designer: accepted. {CLOSE_OK}", at="2026-10-14T08:00:00Z")
    closing.post(41, "Designer: accepted", at="2026-10-14T08:00:00Z")
    token = watch.RECENT.set({})
    try:
        for number, wakes in ((40, False), (41, True)):
            assert watch.role_wakes(WAITING_BARE, "Designer", closing.config, lambda: "",
                                    lambda: watch.designer_cleared(closing.config, "o/r", number)) is wakes
    finally:
        watch.RECENT.reset(token)


def test_design_request_asks_for_the_cleared_check_only_for_the_fallback(closing):
    asked = []
    def cleared():
        asked.append(1)
        return False
    named = executor("Status: waiting on design\nWaiting on: Designer\nKey numbers: 1\nNext: wait")
    assert watch.design_request(named, closing.config, "", cleared) == ["Designer"]
    assert asked == []
    assert watch.design_request(WAITING_BARE, closing.config, "", cleared) == ["Designer"]
    assert asked == [1]


def test_the_board_marks_open_tickets_the_designer_cleared(closing, tmp_path, monkeypatch, capsys):
    thread = "00000000-0000-4000-8000-000000000042"
    with ding.registered_run(thread, tmp_path / "missing.jsonl"):
        pass
    views = {40: {"state": "OPEN", "comments": [{"body": f"Designer: {CLOSE_OK}"}, {"body": "Executor: noted"}]},
             41: {"state": "CLOSED", "comments": [{"body": f"Designer: {CLOSE_OK}"}]},
             42: {"state": "OPEN", "comments": [{"body": f"Designer: {CLOSE_OK}"}, {"body": "Designer: wait"}]}}
    asked = []
    def gh_json(arguments):
        asked.append(int(arguments[2]))
        return views[int(arguments[2])]
    monkeypatch.setattr(ding, "app_server", lambda path: (_ for _ in ()).throw(OSError("offline")))
    monkeypatch.setattr(ding, "repository_roots", lambda: [tmp_path, Path.cwd()])
    monkeypatch.setattr(ding, "issue_map", lambda: {thread: {40, 41, 42}})
    monkeypatch.setattr(ding, "gh_json", gh_json)
    monkeypatch.setattr(config, "load", lambda: closing.config)
    assert ding.main(["board", "--socket", "/fake.sock"]) == 0
    row = capsys.readouterr().out.splitlines()[1].split("\t")
    assert row[3] == "#40 (ready to close),#41,#42" and sorted(asked) == [40, 41, 42]
    asked.clear()
    assert ding.main(["board", "--socket", "/fake.sock", "--no-issue-lookup"]) == 0
    assert "ready to close" not in capsys.readouterr().out and asked == []


def test_watch_commands_config(tmp_path):
    assert settings(tmp_path).watch.commands == ()
    loaded = settings(tmp_path, '[watch]\ncommands = [{ run = "python scripts/idle.py --minutes 20", every_minutes = 10 },'
                                ' { run = "true", every_minutes = 0.5, for = "Designer" }]')
    assert loaded.watch.commands == (config.WatchCommand("python scripts/idle.py --minutes 20", 10),
                                     config.WatchCommand("true", 0.5, "Designer"))
    for entry, message in [("1", "list of tables"), ('{ every_minutes = 1 }', "run must be one command line"),
                           ('{ run = "  ", every_minutes = 1 }', "run must be one command line"),
                           ('{ run = "a\\nb", every_minutes = 1 }', "run must be one command line"),
                           ('{ run = "echo \\"x", every_minutes = 1 }', "run must be one command line"),
                           ('{ run = "true" }', "every_minutes must be a positive"),
                           ('{ run = "true", every_minutes = 0 }', "every_minutes must be a positive"),
                           ('{ run = "true", every_minutes = true }', "every_minutes must be a positive"),
                           ('{ run = "true", every_minutes = 1, for = "" }', "for must be a nonempty"),
                           ('{ run = "true", every_minutes = 1, role = "x" }', "unknown keys: role")]:
        with pytest.raises(ValueError, match=message):
            settings(tmp_path, f"[watch]\ncommands = [{entry}]")
    with pytest.raises(ValueError, match="must be a list of tables"):
        settings(tmp_path, '[watch]\ncommands = "true"')


def due_commands(tmp_path, *runs, every=10):
    return [config.WatchCommand(run, every) for run in runs]


def test_a_command_wakes_once_per_output_and_again_after_it_changes_or_clears(tmp_path):
    out = tmp_path / "out.txt"
    commands = due_commands(tmp_path, "cat out.txt")
    last, failed = {}, set()
    def poll(text):
        out.write_text(text)
        found, pending = watch.command_wakes(commands, tmp_path, last, {}, failed)
        last.clear()
        last.update(pending)
        return [line for _, line, _ in found]
    assert poll("card 3 idle\n") == ["card 3 idle"]
    assert poll("card 3 idle\n") == []
    assert poll("card 3 idle, card 4 idle\n") == ["card 3 idle, card 4 idle"]
    assert poll("") == [] and last == {"cat out.txt": ""}
    assert poll("card 3 idle, card 4 idle\n") == ["card 3 idle, card 4 idle"]


def test_a_command_runs_only_when_due_and_from_the_checkout(tmp_path, monkeypatch):
    (tmp_path / "out.txt").write_text("here")
    commands = due_commands(tmp_path, "cat out.txt", every=1)
    due, clock = {}, [1000.0]
    monkeypatch.setattr(watch.time, "monotonic", lambda: clock[0])
    assert [line for _, line, _ in watch.command_wakes(commands, tmp_path, {}, due, set())[0]] == ["here"]
    clock[0] += 59
    assert watch.command_wakes(commands, tmp_path, {}, due, set())[0] == []
    clock[0] += 1
    assert len(watch.command_wakes(commands, tmp_path, {}, due, set())[0]) == 1


@pytest.mark.parametrize("run, reason", [("sh -c 'echo no route >&2; echo partial; exit 3'", "exit 3: no route"),
                                         ("definitely-not-a-command-here", "No such file"),
                                         ("sleep 5", "timed out after 0.2s")])
def test_a_failing_or_timed_out_command_is_reported_once_then_retried(tmp_path, monkeypatch, capsys, run, reason):
    monkeypatch.setattr(watch, "COMMAND_TIMEOUT", 0.2)
    commands = due_commands(tmp_path, run)
    failed, last = set(), {}
    for _ in range(3):
        found, pending = watch.command_wakes(commands, tmp_path, last, {}, failed)
        assert found == [] and pending == {}
    err = capsys.readouterr().err
    assert err.count("failed") == 1 and reason in err
    assert capsys.readouterr().out == "" and failed == {run}


def test_a_failure_keeps_the_last_output_and_a_success_rearms_the_report(tmp_path, capsys):
    out, state = tmp_path / "out.txt", tmp_path / "ok"
    state.write_text("")
    commands = due_commands(tmp_path, "sh -c 'test -e ok && cat out.txt'")
    last, failed = {}, set()
    out.write_text("busy")
    found, last = watch.command_wakes(commands, tmp_path, last, {}, failed)
    assert len(found) == 1
    state.unlink()
    for _ in range(2):
        assert watch.command_wakes(commands, tmp_path, last, {}, failed) == ([], last)
    state.write_text("")
    assert watch.command_wakes(commands, tmp_path, last, {}, failed)[0] == []   # same output as before the outage
    assert failed == set()
    state.unlink()
    watch.command_wakes(commands, tmp_path, last, {}, failed)
    assert capsys.readouterr().err.count("failed") == 2


@pytest.fixture
def command_watch(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(watch, "collect", lambda *args, **kwargs: [])
    monkeypatch.setattr(watch, "pr_wakes", lambda *args: ([], {}))
    monkeypatch.setattr(watch, "idle", lambda *args: ([], {}))
    for name in ("stale", "unanswered_design", "unrouted_waits", "missing_waiters", "stalled", "finished_waits"):
        monkeypatch.setattr(watch, name, lambda *args: [])
    sleep = time.sleep

    def stop_in_watch(seconds):   # subprocess.run with a timeout also sleeps, through the same module
        if sys._getframe(1).f_globals["__name__"] == watch.__name__:
            raise Stop
        sleep(seconds)
    monkeypatch.setattr(watch.time, "sleep", stop_in_watch)

    def run(*commands, extra=()):
        loaded = config.Config(root=tmp_path, repo="o/r", watch=config.Watch(commands=tuple(commands)))
        monkeypatch.setattr(config, "load", lambda: loaded)
        return ding.main(["watch", "--state", str(tmp_path / "watch.json"), "--interval", "0", "--settle", "0", *extra])
    return run


def test_the_watch_ends_with_a_commands_output_and_does_not_repeat_it_after_a_restart(command_watch, tmp_path, capsys):
    command = config.WatchCommand("printf 'card 3 idle\\n'", 10)
    assert command_watch(command) == 0
    assert capsys.readouterr().out.startswith("card 3 idle\n1 items (")
    assert json.loads((tmp_path / "watch.json").read_text())["command_output"] == {command.run: "card 3 idle"}
    with pytest.raises(Stop):
        command_watch(command)
    assert "card 3 idle" not in capsys.readouterr().out


def test_a_clear_output_is_saved_so_a_restart_wakes_on_the_same_text_again(command_watch, tmp_path, capsys):
    (tmp_path / "out.txt").write_text("busy")
    command = config.WatchCommand("cat out.txt", 10)
    assert command_watch(command) == 0
    (tmp_path / "out.txt").write_text("")
    with pytest.raises(Stop):
        command_watch(command)
    assert json.loads((tmp_path / "watch.json").read_text())["command_output"] == {command.run: ""}
    (tmp_path / "out.txt").write_text("busy")
    capsys.readouterr()
    assert command_watch(command) == 0
    assert "busy" in capsys.readouterr().out


def test_a_failing_command_does_not_end_the_watch(command_watch, capsys):
    with pytest.raises(Stop):
        command_watch(config.WatchCommand("sh -c 'exit 1'", 10))
    captured = capsys.readouterr()
    assert captured.out == "" and "watch command" in captured.err and "exit 1" in captured.err


def test_a_command_wakes_only_the_watch_of_its_role(command_watch, capsys):
    orchestrator = config.WatchCommand("printf orchestrator-text", 10)
    named = config.WatchCommand("printf orchestrator-named", 10, "Orchestrator")
    designer = config.WatchCommand("printf designer-text", 10, "Designer")
    assert command_watch(orchestrator, named, designer) == 0
    out = capsys.readouterr().out
    assert "orchestrator-text" in out and "orchestrator-named" in out and "designer-text" not in out
    assert command_watch(orchestrator, named, designer, extra=["--for", "Designer"]) == 0
    out = capsys.readouterr().out
    assert "designer-text" in out and "orchestrator" not in out


DEPENDENT = "Design: designer\nDepends on: #3, other/repo#4 and #3\nProblem: text with #9\n"


@pytest.fixture
def dependent(monkeypatch, tmp_path):
    """Ticket example/project#42 depends on #3 and other/repo#4; `states` says which of them are open."""
    (tmp_path / config.FILE).write_text('repo = "example/project"\n', encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CODEX_THREAD_ID", "00000000-0000-4000-8000-000000000001")
    states = {"example/project#3": "closed", "other/repo#4": "open"}
    bodies = {("example/project", 42): DEPENDENT}
    monkeypatch.setattr(ding, "ticket_body", lambda repo, number: bodies.get((repo, number), ""))
    monkeypatch.setattr(ding, "ticket_state", lambda reference: states[reference])
    monkeypatch.setattr(ding, "live_ticket_owners", lambda *args: [])
    posted = []
    run = subprocess.run

    def fake_run(argv, *args, **kwargs):
        if argv[:3] == ["gh", "issue", "comment"]:
            posted.append(kwargs["input"])
            return subprocess.CompletedProcess(argv, 0, "https://example.test/comment\n", "")
        return run(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fake_run)
    return SimpleNamespace(states=states, bodies=bodies, posted=posted)


def test_claim_refuses_while_a_dependency_is_open(dependent, capsys):
    assert ding.main(["claim", "example/project#42"]) == 1
    err = capsys.readouterr().err
    assert "other/repo#4" in err and "example/project#3" not in err and "--deps-open" in err
    assert dependent.posted == []


def test_claim_goes_ahead_once_the_dependencies_are_closed(dependent):
    dependent.states["other/repo#4"] = "closed"
    assert ding.main(["claim", "example/project#42"]) == 0
    assert "Dependencies still open" not in dependent.posted[0]


def test_claim_without_a_dependency_line_changes_nothing(dependent):
    dependent.bodies[("example/project", 42)] = "Design: designer\nProblem: needs #4 done first\n"
    assert ding.main(["claim", "example/project#42"]) == 0


def test_claim_with_a_reason_writes_it_in_the_claim_comment(dependent):
    assert ding.main(["claim", "example/project#42", "--deps-open", "the user ruled the order"]) == 0
    assert "Dependencies still open at dispatch: other/repo#4. Reason: the user ruled the order" in dependent.posted[0]


def test_the_dependency_label_comes_from_the_config(dependent, tmp_path):
    (tmp_path / config.FILE).write_text('repo = "example/project"\n[watch]\ndepends_line = "依赖："\n', encoding="utf-8")
    assert ding.main(["claim", "example/project#42"]) == 0
    dependent.bodies[("example/project", 42)] = "依赖：#3、other/repo#4\n"
    assert ding.main(["claim", "example/project#42"]) == 1


def test_depends_line_must_be_one_nonempty_line(tmp_path):
    with pytest.raises(ValueError, match=r"\[watch\] depends_line must be one nonempty line"):
        settings(tmp_path, '[watch]\ndepends_line = ""\n')


def test_new_issue_refuses_an_open_dependency_and_an_override_reaches_the_claim_command(dependent, capsys):
    argv = ["new", "--issue", "42", "--executor", "claude", "--message", "Go"]
    assert ding.main(argv) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and "other/repo#4" in captured.err
    assert ding.main([*argv, "--deps-open", "ruled by the user"]) == 0
    assert "`ding claim example/project#42 --deps-open 'ruled by the user'`" in capsys.readouterr().out
    dependent.states["other/repo#4"] = "closed"
    assert ding.main([*argv, "--deps-open", "unused"]) == 0
    assert "--deps-open" not in capsys.readouterr().out


def test_new_parent_checks_the_parents_dependencies_before_opening_the_sub_ticket(dependent, monkeypatch, capsys):
    opened = []
    monkeypatch.setattr(ding, "create_sub_issue", lambda repo, parent, title, body, rerun=True: opened.append(body) or 90)
    argv = ["new", "--parent", "42", "--title", "Run", "--executor", "claude", "--message", "Go"]
    assert ding.main(argv) == 1
    assert opened == [] and "other/repo#4" in capsys.readouterr().err
    assert ding.main([*argv, "--deps-open", "ruled by the user"]) == 0
    assert opened[0] == "Parent: #42\n\nDependencies still open at dispatch: other/repo#4. Reason: ruled by the user"
    assert "--deps-open" not in capsys.readouterr().out


def test_deps_open_needs_a_reason(dependent, capsys):
    with pytest.raises(SystemExit):
        ding.main(["claim", "example/project#42", "--deps-open", " "])
    assert "--deps-open requires a nonempty reason" in capsys.readouterr().err


def git_in(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True).stdout


@pytest.fixture
def copies_kitchen(monkeypatch, tmp_path):
    """A main checkout with a linked worktree per name; closing and commenting reach no GitHub."""
    main = tmp_path / "main"
    main.mkdir()
    (main / config.FILE).write_text('repo = "example/project"\n', encoding="utf-8")
    git_in(main, "init", "-q", "-b", "main")
    git_in(main, "config", "user.email", "test@example.com")
    git_in(main, "config", "user.name", "Test")
    git_in(main, "add", "-A")
    git_in(main, "commit", "-q", "-m", "Start")
    monkeypatch.chdir(main)
    monkeypatch.setenv("CODEX_THREAD_ID", "00000000-0000-4000-8000-000000000001")
    monkeypatch.setattr(ding, "ticket_owners", lambda repo, number: [])
    closed = []
    run = subprocess.run

    def fake_run(argv, *args, **kwargs):
        if list(argv[:3]) == ["gh", "issue", "close"]:
            closed.append(list(argv[3:]))
            return subprocess.CompletedProcess(argv, 0, "", "")
        if list(argv[:3]) == ["gh", "issue", "comment"]:
            return subprocess.CompletedProcess(argv, 0, "https://example.test/comment\n", "")
        return run(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fake_run)

    def worktree(name):
        path = tmp_path / name
        git_in(main, "worktree", "add", "-q", "-b", name, str(path))
        return path.resolve()

    return SimpleNamespace(main=main, worktree=worktree, closed=closed, tmp=tmp_path)


def registered(*tickets):
    from dkitchen import copies
    return [(entry["ticket"], entry["path"], entry["kind"]) for entry in copies.entries()
            if not tickets or entry["ticket"] in tickets]


def test_claim_registers_the_executors_worktree_but_not_the_main_checkout(copies_kitchen, monkeypatch):
    assert ding.main(["claim", "example/project#42"]) == 0
    assert registered() == []
    tree = copies_kitchen.worktree("wt-42")
    monkeypatch.chdir(tree)
    assert ding.main(["claim", "example/project#42"]) == 0
    assert ding.main(["claim", "example/project#42"]) == 0
    assert registered() == [("example/project#42", str(tree), "worktree")]


def test_own_registers_a_directory_and_refuses_what_could_not_be_removed(copies_kitchen, capsys):
    scratch = copies_kitchen.tmp / "scratch"
    scratch.mkdir()
    assert ding.main(["own", str(scratch), "--ticket", "42"]) == 0
    assert registered() == [("example/project#42", str(scratch.resolve()), "dir")]
    link = copies_kitchen.tmp / "link"
    link.symlink_to(scratch)
    for path in (copies_kitchen.main, link, copies_kitchen.tmp / "missing"):
        assert ding.main(["own", str(path), "--ticket", "42"]) == 1
    assert len(registered()) == 1


def test_close_removes_a_registered_clean_worktree_and_a_directory(copies_kitchen, capsys):
    tree = copies_kitchen.worktree("wt-42")
    scratch = copies_kitchen.tmp / "scratch"
    (scratch / "deep").mkdir(parents=True)
    (scratch / "deep" / "file").write_text("x")
    assert ding.main(["own", str(tree), "--ticket", "42"]) == 0
    assert ding.main(["own", str(scratch), "--ticket", "42"]) == 0
    assert ding.main(["close", "42", "--comment", "Done."]) == 0
    assert copies_kitchen.closed == [["42", "--repo", "example/project", "--comment", "Done."]]
    assert not tree.exists() and not scratch.exists() and copies_kitchen.main.exists()
    assert registered() == []
    out = capsys.readouterr().out
    assert f"removed worktree {tree}" in out and f"removed dir {scratch.resolve()}" in out
    assert str(tree) not in git_in(copies_kitchen.main, "worktree", "list")


def test_close_keeps_a_dirty_worktree_and_reports_it(copies_kitchen, capsys):
    tree = copies_kitchen.worktree("wt-42")
    (tree / "notes.txt").write_text("unsaved")
    assert ding.main(["own", str(tree), "--ticket", "42"]) == 0
    assert ding.main(["close", "42"]) == 0
    assert (tree / "notes.txt").exists()
    assert f"kept worktree {tree}: has uncommitted or untracked files" in capsys.readouterr().out
    assert registered() == [("example/project#42", str(tree), "worktree")]


def test_close_closes_issue_and_keeps_copies_while_a_session_is_working(copies_kitchen, monkeypatch, capsys):
    scratch = copies_kitchen.tmp / "scratch"
    scratch.mkdir()
    assert ding.main(["own", str(scratch), "--ticket", "42"]) == 0
    monkeypatch.setattr(
        ding,
        "inspect_ticket_owners",
        lambda repo, number, path: ding.TicketOwnerStatus(
            owners=["claude:local_1"],
            working=[{"id": "claude:local_1", "name": "Run"}],
            idle_codex=[],
            codex_unreachable=False,
        ),
    )
    assert ding.main(["close", "42"]) == 0
    out = capsys.readouterr().out
    assert "closed example/project#42" in out
    assert f"kept dir {scratch.resolve()}: executor still working: claude:local_1 (Run)" in out
    assert copies_kitchen.closed == [["42", "--repo", "example/project"]] and scratch.exists() and len(registered()) == 1


@pytest.fixture
def orca_close(copies_kitchen, monkeypatch):
    from dkitchen import copies, orca

    scratch = copies_kitchen.tmp / "scratch"
    scratch.mkdir()
    (scratch / "sentinel").write_text("keep")
    assert ding.main(["own", str(scratch), "--ticket", "42"]) == 0
    chat = orca.ExecutorStatus("00000000-0000-4000-8000-000000000001", "done", "worker",
                               str(copies_kitchen.tmp / "chat"), None, None)
    status = SimpleNamespace(orca_owners=(chat,), working=[], idle_codex=[{"status": "idle"}],
                             codex_unreachable=False, probe_errors=(), missing_codex=())
    monkeypatch.setattr(ding, "ticket_owners", lambda *args: ["orca-chat:" + chat.thread_id])
    monkeypatch.setattr(ding, "inspect_ticket_owners", lambda *args, **kwargs: status)
    for action in ("archive_agy_owners", "archive_codex_owners", "remove", "drop"):
        monkeypatch.setattr(copies, action, lambda *args, **kwargs: pytest.fail("unexpected cleanup"))
    run = subprocess.run
    panes = subprocess.CompletedProcess([], 0, "", "")

    def fake_run(argv, *args, **kwargs):
        if list(argv[:2]) == ["tmux", "list-panes"]:
            if panes.returncode is None:
                raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
            return panes
        return run(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fake_run)
    yield SimpleNamespace(chat=chat, status=status, panes=panes, scratch=scratch, closed=copies_kitchen.closed)
    assert (scratch / "sentinel").read_text() == "keep"
    assert ("example/project#42", str(scratch.resolve()), "dir") in registered()


@pytest.mark.parametrize("reason", ["unknown", "still working", "not released", "pending dispatch", "running job"])
def test_orca_close_checks_all_owners_before_any_write(orca_close, reason, capsys):
    orca_close.status.orca_owners += (SimpleNamespace(thread_id="old", blocker=reason),)
    for flags in (["--dry-run"], []):
        assert ding.main(["close", "42", *flags]) == 1
        result = capsys.readouterr()
        assert reason in result.err and "would close" not in result.out
    assert orca_close.closed == []


@pytest.mark.parametrize("field, value", [
    ("working", [{"id": "claude:local_1"}]), ("codex_unreachable", True),
    ("missing_codex", ("missing",)), ("probe_errors", ("socket failed",)), ("idle_codex", [{"status": "unknown"}]),
])
def test_orca_close_requires_verified_native_coowners(orca_close, field, value):
    setattr(orca_close.status, field, value)
    assert ding.main(["close", "42"]) == 1
    assert orca_close.closed == []


def test_close_refuses_when_ticket_history_is_unavailable(orca_close, monkeypatch, capsys):
    def unavailable(*args):
        raise ValueError("invalid owner history")

    monkeypatch.setattr(ding, "ticket_owners", unavailable)
    assert ding.main(["close", "42"]) == 1
    assert "invalid owner history" in capsys.readouterr().err
    assert orca_close.closed == []


@pytest.mark.parametrize("pane", [
    "issue42-job\t0\tpython\t/elsewhere", "train\t0\tpython\t{chat}/subdir",
    "train\t0\tpython\t{scratch}", "truncated",
])
def test_orca_close_refuses_live_or_unverified_tmux_jobs(orca_close, pane, capsys):
    orca_close.panes.stdout = pane.format(chat=orca_close.chat.cwd, scratch=orca_close.scratch)
    assert ding.main(["close", "42"]) == 1
    assert "tmux" in capsys.readouterr().err
    assert orca_close.closed == []


@pytest.mark.parametrize("returncode", [1, None])
def test_orca_close_requires_a_successful_tmux_check(orca_close, capsys, returncode):
    orca_close.panes.returncode = returncode
    orca_close.panes.stderr = "error connecting to /tmp/tmux (Permission denied)"
    assert ding.main(["close", "42"]) == 1
    assert "tmux" in capsys.readouterr().err
    assert orca_close.closed == []


def test_orca_close_after_release_only_closes_the_issue(orca_close, capsys):
    orca_close.panes.stdout = "issue420\t0\tpython\t/other\nissue42\t1\tpython\t/other\nissue42\t0\tbash\t/other"
    assert ding.main(["close", "42", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "would close example/project#42" in out and "keep" in out
    assert orca_close.closed == []
    orca_close.panes.returncode = 1
    orca_close.panes.stderr = "no server running on /tmp/tmux"
    assert ding.main(["close", "42", "--comment", "Done."]) == 0
    assert orca_close.closed == [["42", "--repo", "example/project", "--comment", "Done."]]


@pytest.fixture
def orca_copy(orca_close, copies_kitchen, monkeypatch):
    from dataclasses import replace

    from dkitchen import copies, orca

    tree = copies_kitchen.tmp / "worker's copy $42"
    git_in(copies_kitchen.main, "worktree", "add", "-q", "--detach", str(tree))
    tree = tree.resolve()
    chat = replace(orca_close.chat, cwd=str(tree))
    orca_close.status.orca_owners = (chat,)
    row = {"repo": "example/project", "ticket": 42, "thread_id": chat.thread_id, "worktree_id": f"project::{tree}"}
    ding.save_dispatch(orca.executor_path(chat.thread_id), dict(row, released=True, pending=False))
    ding.save_dispatch(ding.dispatch_path("example/project", 42), dict(row, phase="claimed"))
    copies.record("example/project#42", tree, "worktree", chat.thread_id)
    monkeypatch.setattr(copies, "live_pids_using", lambda path: copies.ProcScan([], 0))
    return tree


def test_orca_close_only_suggests_cleanup_after_success(orca_copy, orca_close, copies_kitchen, capsys, monkeypatch):
    import shlex

    from dkitchen import copies, orca

    before = registered()
    assert ding.main(["close", "42", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert str(orca_copy) in out and "worktree remove" not in out
    with monkeypatch.context() as patch:
        patch.setattr(copies, "call", lambda *a: subprocess.CompletedProcess([], 1, "", "failed"))
        assert ding.main(["close", "42"]) == 1
        assert "worktree remove" not in capsys.readouterr().out
    assert ding.main(["close", "42"]) == 0
    out = capsys.readouterr().out
    command, = [line for line in out.splitlines() if "worktree remove" in line]
    assert shlex.split(command) == ["git", "-C", str(copies_kitchen.main.resolve()), "worktree", "remove", str(orca_copy)]
    assert str(orca_close.scratch) in out and "rm -r" not in out
    assert orca_copy.exists() and registered() == before and orca.protects_copy(orca_copy)


@pytest.mark.parametrize("blocker", ["dirty", "ignored", "shared", "reserved", "in use", "unknown", "held", "missing", "main"])
def test_orca_close_does_not_suggest_unsafe_cleanup(orca_copy, copies_kitchen, monkeypatch, capsys, blocker):
    from dkitchen import copies

    if blocker == "dirty":
        (orca_copy / "unsaved").write_text("keep")
    elif blocker == "ignored":
        (copies_kitchen.main / ".git/info/exclude").write_text("ignored-file\n")
        (orca_copy / "ignored-file").write_text("keep")
    elif blocker == "shared":
        copies.record("example/project#43", orca_copy, "worktree", "other")
    elif blocker == "reserved":
        ding.save_dispatch(ding.dispatch_path("example/project", 43), {"worktree_id": f"other::{orca_copy}"})
    elif blocker == "in use":
        monkeypatch.setattr(copies, "live_pids_using", lambda path: copies.ProcScan([123], 0))
    elif blocker == "unknown":
        monkeypatch.setattr(copies, "live_pids_using", lambda path: copies.ProcScan([], 1))
    elif blocker == "held":
        retention = copies.RetentionCheck(until_matches=((1, "until: #42"),))
        monkeypatch.setattr(copies, "_check_retention", lambda *args, **kwargs: retention)
    elif blocker == "missing":
        git_in(copies_kitchen.main, "worktree", "remove", str(orca_copy))
    elif blocker == "main":
        git_in(copies_kitchen.main, "worktree", "remove", str(orca_copy))
        git_in(copies_kitchen.main, "init", "-q", str(orca_copy))
    before = registered()
    assert ding.main(["close", "42"]) == 0
    out = capsys.readouterr().out
    assert str(orca_copy) in out and "worktree remove" not in out
    assert registered() == before


def _codex_close_env(monkeypatch, owners, sockets_map, *, archive_errors=None):
    """Wire ticket_owners, socket_candidates, and app_server for offline Codex close tests."""
    archived = []
    archive_errors = archive_errors or {}
    monkeypatch.setattr(ding, "ticket_owners", lambda repo, number: list(owners))
    monkeypatch.setattr(ding, "socket_candidates", lambda path: list(sockets_map.keys()))

    @contextlib.contextmanager
    def fake_app_server(sock):
        spec = sockets_map[sock]
        if isinstance(spec, Exception):
            raise spec

        def call(method, params):
            if method == "thread/list":
                return {"data": list(spec), "nextCursor": None}
            if method == "thread/archive":
                tid = params["threadId"]
                if tid in archive_errors:
                    raise archive_errors[tid]
                archived.append((sock, tid))
                return {}
            raise AssertionError(f"unexpected RPC {method}: {params}")

        yield call

    monkeypatch.setattr(ding, "app_server", fake_app_server)
    return archived


@pytest.mark.parametrize("match", ["other owner", "registered copy"])
def test_orca_close_checks_jobs_of_native_successors_and_registered_copies(copies_kitchen, monkeypatch, capsys, match):
    from dkitchen import orca

    chat = orca.ExecutorStatus("00000000-0000-4000-8000-000000000011", "done", "old",
                               str(copies_kitchen.tmp / "chat"), None, None)
    native = "00000000-0000-4000-8000-000000000012"
    archived = _codex_close_env(monkeypatch, [orca.CHAT_PREFIX + chat.thread_id, native],
                                {"/sock/a": [{"id": native, "name": "current", "cwd": str(copies_kitchen.main),
                                              "status": {"type": "idle"}}]})
    monkeypatch.setattr(orca, "executor_status", lambda *a, **kw: chat)
    job = native
    if match == "registered copy":
        job = "00000000-0000-4000-8000-000000000013"
        tree = copies_kitchen.worktree("registered")
        assert ding.main(["own", str(tree), "--ticket", "42"]) == 0
        monkeypatch.chdir(tree)
    record = copies_kitchen.tmp / "job.jsonl"
    with ding.registered_run(job, record) as started:
        assert ding.main(["close", "42"]) == 1
        assert "job running" in capsys.readouterr().err
        ding.append_jsonl(record, {"event": "task_exit", "run_id": started, "thread_id": job, "exit_code": 0})
    assert ding.main(["close", "42"]) == 1
    assert "notify_unknown" in capsys.readouterr().err
    assert copies_kitchen.closed == archived == []


def test_close_idle_codex_owner_closes_removes_copies_and_archives(copies_kitchen, monkeypatch, capsys):
    idle_id = "00000000-0000-4000-8000-000000000011"
    unloaded_id = "00000000-0000-4000-8000-000000000012"
    tree = copies_kitchen.worktree("wt-42")
    scratch = copies_kitchen.tmp / "scratch"
    scratch.mkdir()
    assert ding.main(["own", str(tree), "--ticket", "42"]) == 0
    assert ding.main(["own", str(scratch), "--ticket", "42"]) == 0
    capsys.readouterr()
    archived = _codex_close_env(
        monkeypatch,
        [idle_id, unloaded_id],
        {"/sock/a": [
            {"id": idle_id, "name": "【#42】Idle run", "cwd": str(tree), "status": {"type": "idle"}},
            {"id": unloaded_id, "name": "【#42】Old run", "cwd": str(tree), "status": {"type": "notLoaded"}},
        ]},
    )

    assert ding.main(["close", "42", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "would close example/project#42" in out
    assert f"would archive {idle_id} (【#42】Idle run)" in out
    assert f"would archive {unloaded_id} (【#42】Old run)" in out
    assert f"would remove worktree {tree}" in out
    assert f"would remove dir {scratch.resolve()}" in out
    assert copies_kitchen.closed == [] and archived == [] and tree.exists() and scratch.exists()

    assert ding.main(["close", "42"]) == 0
    out = capsys.readouterr().out
    assert "closed example/project#42" in out
    assert f"archived {idle_id} (【#42】Idle run)" in out
    assert f"archived {unloaded_id} (【#42】Old run)" in out
    assert f"removed worktree {tree}" in out
    assert f"removed dir {scratch.resolve()}" in out
    assert copies_kitchen.closed == [["42", "--repo", "example/project"]]
    assert archived == [("/sock/a", idle_id), ("/sock/a", unloaded_id)]
    assert not tree.exists() and not scratch.exists() and registered() == []


def test_close_active_codex_owner_closes_keeps_copies_and_skips_archive(copies_kitchen, monkeypatch, capsys):
    active_id = "00000000-0000-4000-8000-000000000021"
    idle_id = "00000000-0000-4000-8000-000000000022"
    tree = copies_kitchen.worktree("wt-42")
    scratch = copies_kitchen.tmp / "scratch"
    scratch.mkdir()
    monkeypatch.setenv("CODEX_THREAD_ID", active_id)
    assert ding.main(["own", str(tree), "--ticket", "42"]) == 0
    assert ding.main(["own", str(scratch), "--ticket", "42"]) == 0
    capsys.readouterr()
    archived = _codex_close_env(
        monkeypatch,
        [active_id, idle_id],
        {
            "/sock/peer": [
                {"id": active_id, "name": "【#42】Active run", "cwd": str(tree), "status": {"type": "notLoaded"}},
            ],
            "/sock/main": [
                {"id": active_id, "name": "【#42】Active run", "cwd": str(tree), "status": {"type": "active"}},
                {"id": idle_id, "name": "【#42】Idle run", "cwd": str(tree), "status": {"type": "idle"}},
            ],
        },
    )

    assert ding.main(["close", "42", "--dry-run"]) == 0
    dry_out = capsys.readouterr().out
    assert "would close example/project#42" in dry_out
    assert f"would archive {idle_id} (【#42】Idle run)" in dry_out
    assert f"would archive {active_id}" not in dry_out
    assert f"kept worktree {tree}: executor still working: {active_id} (【#42】Active run)" in dry_out
    assert f"kept dir {scratch.resolve()}: executor still working: {active_id} (【#42】Active run)" in dry_out
    assert copies_kitchen.closed == [] and archived == []

    assert ding.main(["close", "42"]) == 0
    out = capsys.readouterr().out
    assert "closed example/project#42" in out
    assert f"archived {idle_id} (【#42】Idle run)" in out
    assert f"archived {active_id}" not in out
    assert f"kept worktree {tree}: executor still working: {active_id} (【#42】Active run)" in out
    assert f"kept dir {scratch.resolve()}: executor still working: {active_id} (【#42】Active run)" in out
    assert copies_kitchen.closed == [["42", "--repo", "example/project"]]
    assert archived == [("/sock/main", idle_id)]
    assert tree.exists() and scratch.exists() and len(registered()) == 2


def test_close_unreachable_app_server_closes_warns_and_keeps_copies(copies_kitchen, monkeypatch, capsys):
    owner_id = "00000000-0000-4000-8000-000000000031"
    tree = copies_kitchen.worktree("wt-42")
    assert ding.main(["own", str(tree), "--ticket", "42"]) == 0
    monkeypatch.setattr(ding, "ticket_owners", lambda repo, number: [owner_id])
    monkeypatch.setattr(ding, "socket_candidates", lambda path: (_ for _ in ()).throw(ValueError("no socket")))

    assert ding.main(["close", "42", "--dry-run"]) == 0
    captured = capsys.readouterr()
    assert "would close example/project#42" in captured.out
    assert f"kept worktree {tree}: could not check Codex owners (App Server unreachable)" in captured.out
    assert "could not check the ticket's Codex owners" in captured.err
    assert copies_kitchen.closed == [] and tree.exists()

    assert ding.main(["close", "42"]) == 0
    captured = capsys.readouterr()
    assert "closed example/project#42" in captured.out
    assert f"kept worktree {tree}: could not check Codex owners (App Server unreachable)" in captured.out
    assert "could not check the ticket's Codex owners" in captured.err
    assert copies_kitchen.closed == [["42", "--repo", "example/project"]]
    assert tree.exists() and len(registered()) == 1


def test_close_reports_codex_archive_failure_and_ignores_unreachable_peer_socket(copies_kitchen, monkeypatch, capsys):
    bad_id = "00000000-0000-4000-8000-000000000041"
    ok_id = "00000000-0000-4000-8000-000000000042"
    scratch = copies_kitchen.tmp / "scratch"
    scratch.mkdir()
    assert ding.main(["own", str(scratch), "--ticket", "42"]) == 0
    capsys.readouterr()
    archived = _codex_close_env(
        monkeypatch,
        [bad_id, ok_id],
        {
            "/sock/ok": [
                {"id": bad_id, "name": "【#42】First", "cwd": str(scratch), "status": {"type": "notLoaded"}},
                {"id": ok_id, "name": "【#42】Second", "cwd": str(scratch), "status": {"type": "idle"}},
            ],
            "/sock/desktop-401": ding.AppServerUnavailable("Handshake status 401 Unauthorized"),
        },
        archive_errors={bad_id: ding.AppServerError("cannot archive\nsecond line")},
    )

    assert ding.main(["close", "42"]) == 0
    captured = capsys.readouterr()
    assert "closed example/project#42" in captured.out
    assert f"archived {ok_id} (【#42】Second)" in captured.out
    assert f"removed dir {scratch.resolve()}" in captured.out
    err_lines = [line for line in captured.err.splitlines() if line]
    assert err_lines == [f"ding: could not archive {bad_id} (【#42】First): cannot archive second line"]
    assert archived == [("/sock/ok", ok_id)]
    assert not scratch.exists() and registered() == []


def test_close_partial_probe_with_unfound_codex_owner_keeps_copies_and_archives_found_idle(
    copies_kitchen, monkeypatch, capsys
):
    idle_id = "00000000-0000-4000-8000-000000000051"
    missing_id = "00000000-0000-4000-8000-000000000052"
    tree = copies_kitchen.worktree("wt-42")
    assert ding.main(["own", str(tree), "--ticket", "42"]) == 0
    capsys.readouterr()
    archived = _codex_close_env(
        monkeypatch,
        [idle_id, missing_id],
        {
            "/sock/ok": [
                {"id": idle_id, "name": "【#42】Idle run", "cwd": str(tree), "status": {"type": "idle"}},
            ],
            "/sock/desktop-401": ding.AppServerUnavailable("Handshake status 401 Unauthorized\nwith details"),
        },
    )
    expected_keep = (
        f"kept worktree {tree}: could not verify Codex owners "
        "(failed sockets: /sock/desktop-401: Handshake status 401 Unauthorized with details)"
    )

    assert ding.main(["close", "42", "--dry-run"]) == 0
    dry = capsys.readouterr()
    assert "would close example/project#42" in dry.out
    assert f"would archive {idle_id} (【#42】Idle run)" in dry.out
    assert expected_keep in dry.out
    dry_err = [line for line in dry.err.splitlines() if line]
    assert len(dry_err) == 1 and missing_id in dry_err[0] and "/sock/desktop-401" in dry_err[0]
    assert copies_kitchen.closed == [] and archived == [] and tree.exists()

    assert ding.main(["close", "42"]) == 0
    live = capsys.readouterr()
    assert "closed example/project#42" in live.out
    assert f"archived {idle_id} (【#42】Idle run)" in live.out
    assert expected_keep in live.out
    live_err = [line for line in live.err.splitlines() if line]
    assert len(live_err) == 1 and missing_id in live_err[0] and "/sock/desktop-401" in live_err[0]
    assert copies_kitchen.closed == [["42", "--repo", "example/project"]]
    assert archived == [("/sock/ok", idle_id)]
    assert tree.exists() and len(registered()) == 1


def test_close_partial_probe_with_no_codex_owners_found_keeps_copies(copies_kitchen, monkeypatch, capsys):
    missing_id = "00000000-0000-4000-8000-000000000053"
    scratch = copies_kitchen.tmp / "scratch"
    scratch.mkdir()
    assert ding.main(["own", str(scratch), "--ticket", "42"]) == 0
    capsys.readouterr()
    archived = _codex_close_env(
        monkeypatch,
        [missing_id],
        {
            "/sock/ok": [],
            "/sock/desktop-401": ding.AppServerUnavailable("Handshake status 401 Unauthorized"),
        },
    )

    assert ding.main(["close", "42"]) == 0
    captured = capsys.readouterr()
    assert "closed example/project#42" in captured.out
    assert (
        f"kept dir {scratch.resolve()}: could not verify Codex owners "
        "(failed sockets: /sock/desktop-401: Handshake status 401 Unauthorized)"
    ) in captured.out
    err_lines = [line for line in captured.err.splitlines() if line]
    assert len(err_lines) == 1 and missing_id in err_lines[0] and "/sock/desktop-401" in err_lines[0]
    assert copies_kitchen.closed == [["42", "--repo", "example/project"]]
    assert archived == [] and scratch.exists() and len(registered()) == 1


def test_close_never_touches_a_path_that_is_not_registered_to_the_ticket(copies_kitchen, monkeypatch):
    other, bystander = copies_kitchen.tmp / "other", copies_kitchen.tmp / "bystander"
    other.mkdir()
    bystander.mkdir()
    assert ding.main(["own", str(other), "--ticket", "7"]) == 0
    assert ding.main(["close", "42"]) == 0
    assert other.exists() and bystander.exists()
    assert registered() == [("example/project#7", str(other.resolve()), "dir")]


def test_close_skips_a_missing_path_and_keeps_a_shared_one(copies_kitchen, capsys):
    gone, shared = copies_kitchen.tmp / "gone", copies_kitchen.tmp / "shared"
    gone.mkdir()
    shared.mkdir()
    for path, number in ((gone, "42"), (shared, "42"), (shared, "43")):
        assert ding.main(["own", str(path), "--ticket", number]) == 0
    gone.rmdir()
    assert ding.main(["close", "42"]) == 0
    out = capsys.readouterr().out
    assert f"dropped dir {gone.resolve()}: no longer exists" in out
    assert f"kept dir {shared.resolve()}: also registered to example/project#43" in out
    assert shared.exists() and registered() == [("example/project#43", str(shared.resolve()), "dir")]


def test_close_keeps_a_directory_that_holds_the_current_directory(copies_kitchen, monkeypatch, capsys):
    scratch = copies_kitchen.main / "scratch"
    (scratch / "inside").mkdir(parents=True)
    assert ding.main(["own", str(scratch), "--ticket", "42"]) == 0
    monkeypatch.chdir(scratch / "inside")
    assert ding.main(["close", "42"]) == 0
    assert scratch.exists() and "holds the current directory" in capsys.readouterr().out


def test_close_dry_run_changes_nothing(copies_kitchen, capsys):
    tree = copies_kitchen.worktree("wt-42")
    scratch = copies_kitchen.tmp / "scratch"
    scratch.mkdir()
    assert ding.main(["own", str(tree), "--ticket", "42"]) == 0
    assert ding.main(["own", str(scratch), "--ticket", "42"]) == 0
    assert ding.main(["close", "42", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "would close example/project#42" in out and f"would remove worktree {tree}" in out
    assert copies_kitchen.closed == [] and tree.exists() and scratch.exists() and len(registered()) == 2


def test_a_failed_gh_close_removes_nothing(copies_kitchen, monkeypatch, capsys):
    scratch = copies_kitchen.tmp / "scratch"
    scratch.mkdir()
    assert ding.main(["own", str(scratch), "--ticket", "42"]) == 0
    run = subprocess.run
    monkeypatch.setattr(subprocess, "run", lambda argv, *a, **k: subprocess.CompletedProcess(argv, 1, "", "boom")
                        if list(argv[:3]) == ["gh", "issue", "close"] else run(argv, *a, **k))
    assert ding.main(["close", "42"]) == 1
    assert "boom" in capsys.readouterr().err and scratch.exists()


def test_storage_config_parsing_and_validation(tmp_path, monkeypatch):
    loaded = settings(tmp_path, 'repo = "o/r"\n[storage]\nscratch_root = "/tmp/scratch"\n'
                                'ignore_dirty = ["SAGE", "*.tmp"]\nretention_file = "configs/retention.yaml"\n')
    assert loaded.storage.scratch_root == "/tmp/scratch"
    assert loaded.storage.ignore_dirty == ("SAGE", "*.tmp")
    assert loaded.storage.retention_file == "configs/retention.yaml"
    with pytest.raises(ValueError, match="ignore_dirty"):
        settings(tmp_path, '[storage]\nignore_dirty = "SAGE"\n')
    with pytest.raises(ValueError, match="scratch_root"):
        settings(tmp_path, '[storage]\nscratch_root = 123\n')
    fake_home = tmp_path / "home-dir"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    symlink_to_root = tmp_path / "root-link"
    symlink_to_root.symlink_to("/")
    for bad in ("/", "///", "~", "~/scratch", "$HOME", "$HOME/scratch", "${HOME}/scratch",
                "relative/scratch", "/tmp/../scratch", str(fake_home), str(symlink_to_root)):
        with pytest.raises(ValueError, match="scratch_root"):
            settings(tmp_path, f'[storage]\nscratch_root = "{bad}"\n')


def test_close_removes_worktree_with_only_disposable_caches_and_symlinks(copies_kitchen, capsys):
    tree = copies_kitchen.worktree("wt-42")
    (copies_kitchen.main / "SAGE").mkdir()
    (tree / "SAGE").symlink_to(copies_kitchen.main / "SAGE")
    (tree / ".pytest_cache" / "v").mkdir(parents=True)
    (tree / ".pytest_cache" / "v" / "cache").write_text("x")
    (tree / "__pycache__").mkdir()
    (tree / "__pycache__" / "mod.pyc").write_bytes(b"pyc")
    (tree / "custom.tmp").write_text("temp")
    (copies_kitchen.main / ".dkitchen.toml").write_text(
        'repo = "example/project"\n[storage]\nignore_dirty = ["*.tmp"]\n', encoding="utf-8")
    assert ding.main(["own", str(tree), "--ticket", "42"]) == 0
    assert ding.main(["close", "42"]) == 0
    assert not tree.exists()
    assert f"removed worktree {tree}" in capsys.readouterr().out
    assert registered() == []


@pytest.mark.parametrize("transport", ["native", "orca"])
def test_close_emits_manifest_only_for_namespaced_scratch_without_deleting(
        copies_kitchen, monkeypatch, capsys, transport, request):
    from dkitchen import copies
    if transport == "orca":
        request.getfixturevalue("orca_close")
    scratch_root = copies_kitchen.tmp / "scratch-root"
    ticket_scratch = scratch_root / "example" / "project" / "42"
    (ticket_scratch / "sub").mkdir(parents=True)
    (ticket_scratch / "sub" / "data.bin").write_text("payload", encoding="utf-8")
    (ticket_scratch / "extra.txt").write_text("12345", encoding="utf-8")
    (copies_kitchen.main / ".dkitchen.toml").write_text(
        f'repo = "example/project"\n[storage]\nscratch_root = "{scratch_root}"\n', encoding="utf-8")

    monkeypatch.setattr(copies, "live_pids_using", lambda path: copies.ProcScan([], 0))
    expected_sha = copies.scratch_manifest_sha256("example/project#42", str(ticket_scratch.resolve()), 12)

    assert ding.main(["close", "42", "--dry-run"]) == 0
    dry_out = capsys.readouterr().out
    assert "scratch cleanup manifest (not deleted; user approval required):" in dry_out
    assert "ticket: example/project#42" in dry_out
    assert f"path: {ticket_scratch.resolve()}" in dry_out
    assert "bytes: 12" in dry_out
    assert f"manifest_sha256: {expected_sha}" in dry_out
    assert f"批准清理 / 清单 SHA-256: {expected_sha} / 目录: {ticket_scratch.resolve()}" in dry_out
    assert ticket_scratch.exists()

    monkeypatch.setattr(copies, "live_pids_using", lambda path: copies.ProcScan([99999], 2))
    assert ding.main(["close", "42"]) == 0
    busy_out = capsys.readouterr().out
    assert "in use by live process(es): 99999; unreadable_procs: 2" in busy_out
    assert "manifest_sha256:" not in busy_out
    assert ticket_scratch.exists()

    monkeypatch.setattr(copies, "live_pids_using", lambda path: copies.ProcScan([], 0))
    assert ding.main(["close", "42"]) == 0
    real_out = capsys.readouterr().out
    assert f"manifest_sha256: {expected_sha}" in real_out
    assert "removed scratch" not in real_out
    assert ticket_scratch.exists()
    assert (ticket_scratch / "sub" / "data.bin").read_text(encoding="utf-8") == "payload"


def test_close_scratch_repo_ticket_namespacing_prevents_cross_repo_collision(copies_kitchen, monkeypatch, capsys):
    from dkitchen import copies
    scratch_root = copies_kitchen.tmp / "shared-scratch"
    repo_a = scratch_root / "example" / "repo-a" / "42"
    repo_b = scratch_root / "example" / "repo-b" / "42"
    flat_legacy = scratch_root / "42"
    for directory, content in ((repo_a, "aaa"), (repo_b, "bbbbbbbbbb"), (flat_legacy, "legacy")):
        directory.mkdir(parents=True)
        (directory / "data.txt").write_text(content, encoding="utf-8")
    (copies_kitchen.main / ".dkitchen.toml").write_text(
        f'repo = "example/repo-a"\n[storage]\nscratch_root = "{scratch_root}"\n', encoding="utf-8")
    monkeypatch.setattr(copies, "live_pids_using", lambda path: copies.ProcScan([], 0))

    assert ding.main(["close", "42"]) == 0
    out = capsys.readouterr().out
    assert f"path: {repo_a.resolve()}" in out
    assert "ticket: example/repo-a#42" in out
    assert "bytes: 3" in out
    assert str(repo_b.resolve()) not in out
    assert f"path: {flat_legacy.resolve()}" not in out
    assert repo_a.exists() and repo_b.exists() and flat_legacy.exists()


def test_close_runtime_rejects_invalid_scratch_root_and_skips(copies_kitchen, capsys):
    from dkitchen import config, copies
    for bad in ("/", "~", "$HOME/scratch", "relative/path"):
        cfg = config.Config(
            root=copies_kitchen.main,
            repo="example/project",
            storage=config.Storage(scratch_root=bad),
        )
        result = copies._report_scratch_manifest(cfg, "example/project", 42, set(), copies.RetentionCheck())
        captured = capsys.readouterr()
        assert result is None
        assert "skipping scratch manifest" in captured.err
        assert "manifest_sha256" not in captured.out


def test_close_warns_on_retention_file_before_manifest_and_skips_referenced_scratch(copies_kitchen, monkeypatch, capsys):
    from dkitchen import copies
    scratch_root = copies_kitchen.tmp / "scratch-root"
    ticket_scratch = scratch_root / "example" / "project" / "42"
    ticket_scratch.mkdir(parents=True)
    (ticket_scratch / "data.bin").write_text("keep-me", encoding="utf-8")
    retention = copies_kitchen.main / "configs" / "retention.yaml"
    retention.parent.mkdir(parents=True)
    retention.write_text(
        "entries:\n"
        "  - path: outputs/run-a\n"
        "    until: '#42 finishes'\n"
        '  - {"host": "dev", "path": "outputs/run-c", "tier": "甲", "until": "#42 关票"}\n'
        "  - path: outputs/run-b\n"
        "    until: '#420 finishes'\n",
        encoding="utf-8",
    )
    (copies_kitchen.main / ".dkitchen.toml").write_text(
        f'repo = "example/project"\n[storage]\nscratch_root = "{scratch_root}"\n'
        'retention_file = "configs/retention.yaml"\n',
        encoding="utf-8",
    )
    order: list[str] = []
    real_check = copies._check_retention
    real_report = copies._report_scratch_manifest

    def tracked_check(*args, **kwargs):
        order.append("retention")
        return real_check(*args, **kwargs)

    def tracked_report(*args, **kwargs):
        order.append("scratch")
        return real_report(*args, **kwargs)

    monkeypatch.setattr(copies, "_check_retention", tracked_check)
    monkeypatch.setattr(copies, "_report_scratch_manifest", tracked_report)
    monkeypatch.setattr(copies, "live_pids_using", lambda path: copies.ProcScan([], 0))

    assert ding.main(["close", "42", "--dry-run"]) == 0
    captured = capsys.readouterr()
    assert order == ["retention", "scratch"]
    assert "referencing #42:" in captured.err
    assert "until: '#42 finishes'" in captured.err
    assert '"until": "#42 关票"' in captured.err
    assert "#420" not in captured.err
    assert f"skipped scratch {ticket_scratch.resolve()}: referenced by retention file" in captured.out
    assert "manifest_sha256" not in captured.out
    assert "批准清理" not in captured.out
    assert ticket_scratch.exists()

    # Path-only reference (without `until: #42`) also warns and skips scratch.
    retention.write_text(
        f"# Source: {ticket_scratch.resolve()}/approved-lists/final.tsv\n"
        f"# Unrelated: {scratch_root.resolve()}/example/project/420/other.tsv\n",
        encoding="utf-8",
    )
    assert ding.main(["close", "42"]) == 0
    captured = capsys.readouterr()
    assert "referencing scratch for #42:" in captured.err
    assert "approved-lists/final.tsv" in captured.err
    assert "420/other.tsv" not in captured.err
    assert f"skipped scratch {ticket_scratch.resolve()}: referenced by retention file" in captured.out
    assert "manifest_sha256" not in captured.out
    assert ticket_scratch.exists()

    # Non-matching #420 path reference must not falsely block #42.
    retention.write_text(f"# Unrelated: {scratch_root.resolve()}/example/project/420/other.tsv\n", encoding="utf-8")
    assert ding.main(["close", "42"]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert "manifest_sha256:" in captured.out
    assert ticket_scratch.exists()

    # Unreadable retention file fails closed: warns and skips scratch manifest.
    real_read_text = Path.read_text
    monkeypatch.setattr(Path, "read_text", lambda self, *a, **k: (_ for _ in ()).throw(PermissionError("denied"))
                        if self == retention else real_read_text(self, *a, **k))
    assert ding.main(["close", "42"]) == 0
    captured = capsys.readouterr()
    assert "could not read retention file" in captured.err
    assert f"skipped scratch {ticket_scratch.resolve()}: retention file" in captured.out
    assert "manifest_sha256" not in captured.out
    assert ticket_scratch.exists()


def test_live_pids_using_reports_unreadable_proc_count_instead_of_zero(copies_kitchen, monkeypatch, capsys):
    import shutil
    from dkitchen import copies
    target = copies_kitchen.tmp / "scratch-root" / "example" / "project" / "42"
    other = copies_kitchen.tmp / "elsewhere"
    target.mkdir(parents=True)
    other.mkdir()
    (target / "file.bin").write_text("abc", encoding="utf-8")

    fake_proc = copies_kitchen.tmp / "fake-proc"
    # 1001: cwd inside target
    (fake_proc / "1001" / "fd").mkdir(parents=True)
    (fake_proc / "1001" / "cwd").symlink_to(target)
    # 1002: open fd inside target
    (fake_proc / "1002" / "fd").mkdir(parents=True)
    (fake_proc / "1002" / "cwd").symlink_to(other)
    (fake_proc / "1002" / "fd" / "3").symlink_to(target / "file.bin")
    # 1003: readable, unrelated
    (fake_proc / "1003" / "fd").mkdir(parents=True)
    (fake_proc / "1003" / "cwd").symlink_to(other)
    (fake_proc / "1003" / "fd" / "0").symlink_to(other)
    # 1004: both cwd and fd raise PermissionError (counted once)
    (fake_proc / "1004" / "fd").mkdir(parents=True)
    (fake_proc / "1004" / "cwd").symlink_to(other)
    # 1005: cwd readable elsewhere, fd iterdir raises PermissionError (counted once)
    (fake_proc / "1005" / "fd").mkdir(parents=True)
    (fake_proc / "1005" / "cwd").symlink_to(other)
    # 1006: exited mid-scan (FileNotFoundError) — not unreadable
    (fake_proc / "1006").mkdir(parents=True)

    real_readlink = os.readlink
    real_iterdir = Path.iterdir

    def fake_readlink(path):
        s = str(path)
        if "/1004/cwd" in s:
            raise PermissionError("ptrace denied")
        return real_readlink(path)

    def fake_iterdir(self):
        s = str(self)
        if s.endswith("/1004/fd") or s.endswith("/1005/fd"):
            raise PermissionError("ptrace denied")
        return real_iterdir(self)

    monkeypatch.setattr(os, "readlink", fake_readlink)
    monkeypatch.setattr(Path, "iterdir", fake_iterdir)

    scan = copies.live_pids_using(target, proc_root=fake_proc)
    assert scan == copies.ProcScan([1001, 1002], 2)
    assert scan.live_pids == [1001, 1002]
    assert scan.unreadable_count == 2

    # When only unreadable processes remain, unreadable_count > 0 is reported and surfaced alongside manifest.
    for pid in ("1001", "1002"):
        shutil.rmtree(fake_proc / pid)
    scan_only_unreadable = copies.live_pids_using(target, proc_root=fake_proc)
    assert scan_only_unreadable == copies.ProcScan([], 2)

    real_live_pids = copies.live_pids_using
    (copies_kitchen.main / ".dkitchen.toml").write_text(
        f'repo = "example/project"\n[storage]\nscratch_root = "{copies_kitchen.tmp / "scratch-root"}"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(copies, "live_pids_using", lambda path: scan_only_unreadable)
    assert ding.main(["close", "42"]) == 0
    captured = capsys.readouterr()
    assert "unreadable_procs: 2" in captured.out
    assert "unreadable_procs: 2" in captured.err
    assert "0 processes" not in captured.out
    assert "manifest_sha256:" in captured.out
    assert target.exists()

    # Unreadable proc_root itself also returns unreadable_count > 0 rather than 0.
    monkeypatch.setattr(Path, "iterdir", lambda self: (_ for _ in ()).throw(PermissionError("no /proc"))
                        if self == fake_proc else real_iterdir(self))
    monkeypatch.setattr(copies, "live_pids_using", real_live_pids)
    assert copies.live_pids_using(target, proc_root=fake_proc).unreadable_count == 1


def test_live_pids_using_macos_lsof_fallback(tmp_path, monkeypatch):
    from dkitchen import copies

    target = (tmp_path / "ScratchDir").resolve()
    target.mkdir()
    other = (tmp_path / "other").resolve()
    other.mkdir()
    real_is_dir = Path.is_dir
    monkeypatch.setattr(Path, "is_dir", lambda self: False if self == Path("/proc") else real_is_dir(self))
    monkeypatch.setattr(copies.sys, "platform", "darwin")
    monkeypatch.setattr(copies.shutil, "which", lambda name: "/usr/sbin/lsof" if name == "lsof" else None)

    me = os.getpid()
    p1, p2, p3, p9 = me + 1, me + 2, me + 3, me + 9
    calls = []

    def fake_run(argv, **kwargs):
        calls.append((argv, kwargs))
        stdout = "\n".join([
            f"p{me}", "fcwd", f"n{target}",
            f"p{p1}", "fcwd", f"n{target}", "f3", f"n{target / 'a.bin'}",
            f"p{p2}", "fcwd", f"n{other}", "f4", f"n{target / 'sub' / 'b.bin'}",
            f"p{p3}", "fcwd", f"n{other}", "f5", "n->0x1234", "f6", "n127.0.0.1:8080", "f7", f"n{str(target) + '2'}",
        ]) + "\n"
        return subprocess.CompletedProcess(argv, 0, stdout=stdout, stderr="")

    monkeypatch.setattr(copies.subprocess, "run", fake_run)
    assert copies.live_pids_using(target) == copies.ProcScan([p1, p2], 0)
    assert calls[0][0] == ["/usr/sbin/lsof", "-n", "-P", "-d", "cwd,0-2147483647", "-F", "pfn"]
    assert calls[0][1]["cwd"] == "/"

    # On case-insensitive APFS, a configured path with different casing still matches lsof's vnode casing.
    wrong_case = tmp_path.resolve() / "scratchdir"
    with monkeypatch.context() as m:
        m.setattr(copies, "_vnode_path", lambda path: str(target))
        assert copies.live_pids_using(wrong_case) == copies.ProcScan([p1, p2], 0)
    if hasattr(copies.fcntl, "F_GETPATH"):
        assert copies._vnode_path(wrong_case) == str(target)

    # rc == 1 with empty stderr and stdout means 0 matching processes, not unreadable.
    monkeypatch.setattr(copies.subprocess, "run",
                        lambda argv, **kw: subprocess.CompletedProcess(argv, 1, stdout="", stderr=""))
    assert copies.live_pids_using(target) == copies.ProcScan([], 0)

    # rc == 1 with non-empty stdout and empty stderr is a partial/error exit: fail closed while keeping matched PIDs.
    monkeypatch.setattr(copies.subprocess, "run",
                        lambda argv, **kw: subprocess.CompletedProcess(
                            argv, 1, stdout=f"p{p9}\nfcwd\nn{target}\n", stderr=""))
    assert copies.live_pids_using(target) == copies.ProcScan([p9], 1)

    # Unexpected error, stderr output, timeout, or missing lsof fail closed with unreadable_count == 1.
    monkeypatch.setattr(copies.subprocess, "run",
                        lambda argv, **kw: subprocess.CompletedProcess(argv, 1, stdout="", stderr="lsof: warning\n"))
    assert copies.live_pids_using(target) == copies.ProcScan([], 1)

    monkeypatch.setattr(copies.subprocess, "run",
                        lambda argv, **kw: subprocess.CompletedProcess(argv, 2, stdout="", stderr=""))
    assert copies.live_pids_using(target) == copies.ProcScan([], 1)

    def raise_timeout(argv, **kw):
        raise subprocess.TimeoutExpired(argv, 15)

    monkeypatch.setattr(copies.subprocess, "run", raise_timeout)
    assert copies.live_pids_using(target) == copies.ProcScan([], 1)

    monkeypatch.setattr(copies.shutil, "which", lambda name: None)
    assert copies.live_pids_using(target) == copies.ProcScan([], 1)

    # Non-Darwin or custom nonexistent proc_root never invokes lsof and preserves ProcScan([], 0).
    monkeypatch.setattr(copies.subprocess, "run", lambda *a, **kw: pytest.fail("lsof must not run"))
    monkeypatch.setattr(copies.shutil, "which", lambda name: "/usr/sbin/lsof")
    assert copies.live_pids_using(target, proc_root=tmp_path / "missing-proc") == copies.ProcScan([], 0)
    monkeypatch.setattr(copies.sys, "platform", "linux")
    assert copies.live_pids_using(target) == copies.ProcScan([], 0)


def _http_response(status: str, headers: dict[str, str], body: str = "") -> str:
    head = "\r\n".join(f"{name}: {value}" for name, value in headers.items())
    return f"HTTP/2.0 {status}\n{head}\r\n\r\n{body}"


def test_github_parse_http_response_handles_mixed_crlf_redirects_304_and_plain_json():
    raw = (
        "HTTP/2.0 301 Moved Permanently\r\nLocation: /new\r\n\r\n"
        + _http_response("200 OK", {"ETag": '"v1"', "X-RateLimit-Remaining": "4999"}, '[{"id": 1}]')
    )
    status, headers, body = github.parse_http_response(raw)
    assert status == 200
    assert headers == {"etag": '"v1"', "x-ratelimit-remaining": "4999"}
    assert body == '[{"id": 1}]'

    status304, headers304, body304 = github.parse_http_response(
        _http_response("304 Not Modified", {"Etag": '"v1"', "X-Ratelimit-Remaining": "4999"}),
    )
    assert status304 == 304 and headers304["etag"] == '"v1"' and body304 == ""

    assert github.parse_http_response('{"plain": true}') == (None, {}, '{"plain": true}')


def test_github_rest_get_caches_revalidates_304_updates_200_and_self_heals_corrupt_cache(monkeypatch):
    t0 = 1_790_000_000.0
    calls: list[list[str]] = []
    responses = [
        subprocess.CompletedProcess(
            [], 0,
            _http_response(
                "200 OK",
                {
                    "ETag": '"e1"',
                    "X-RateLimit-Limit": "5000",
                    "X-RateLimit-Remaining": "4998",
                    "X-RateLimit-Reset": str(int(t0 + 3600)),
                    "X-RateLimit-Resource": "core",
                },
                '[{"id": 1}]',
            ),
            "",
        ),
        subprocess.CompletedProcess(
            [], 1,
            _http_response(
                "304 Not Modified",
                {
                    "ETag": '"e1"',
                    "X-RateLimit-Limit": "5000",
                    "X-RateLimit-Remaining": "4998",
                    "X-RateLimit-Reset": str(int(t0 + 3600)),
                },
            ),
            "gh: HTTP 304\n",
        ),
        subprocess.CompletedProcess(
            [], 0,
            _http_response(
                "200 OK",
                {
                    "ETag": '"e2"',
                    "X-RateLimit-Limit": "5000",
                    "X-RateLimit-Remaining": "4997",
                    "X-RateLimit-Reset": str(int(t0 + 3600)),
                },
                '[{"id": 2}]',
            ),
            "",
        ),
        subprocess.CompletedProcess(
            [], 0,
            _http_response("200 OK", {"ETag": '"e3"'}, '[{"id": 3}]'),
            "",
        ),
    ]

    def fake_run(argv, **kwargs):
        calls.append(list(argv))
        return responses.pop(0)

    monkeypatch.setattr(github.subprocess, "run", fake_run)
    path = "repos/o/r/issues/comments?sort=updated&direction=desc&per_page=100&page=1"

    assert github.rest_get(path, ttl=45.0, now=t0) == [{"id": 1}]
    assert len(calls) == 1
    assert calls[0] == ["gh", "api", "-i", path]

    root = github.state_root()
    cache_files = list((root / "cache").glob("*.json"))
    assert len(cache_files) == 1
    assert (root.stat().st_mode & 0o777) == 0o700
    assert (cache_files[0].stat().st_mode & 0o777) == 0o600
    cached_limit = github.cached_rate_limit("core")
    assert cached_limit is not None and cached_limit.remaining == 4998 and cached_limit.limit == 5000

    assert github.rest_get(path, ttl=45.0, now=t0 + 20.0) == [{"id": 1}]
    assert len(calls) == 1

    assert github.rest_get(path, ttl=45.0, now=t0 + 60.0) == [{"id": 1}]
    assert len(calls) == 2
    assert calls[1] == ["gh", "api", "-i", "-H", 'If-None-Match: "e1"', path]
    assert github.rest_get(path, ttl=45.0, now=t0 + 80.0) == [{"id": 1}]
    assert len(calls) == 2

    assert github.rest_get(path, ttl=45.0, now=t0 + 120.0) == [{"id": 2}]
    assert len(calls) == 3
    assert calls[2] == ["gh", "api", "-i", "-H", 'If-None-Match: "e1"', path]

    cache_files[0].write_text("{truncated", encoding="utf-8")
    assert github.rest_get(path, ttl=45.0, now=t0 + 125.0) == [{"id": 3}]
    assert len(calls) == 4
    assert calls[3] == ["gh", "api", "-i", path]


def test_github_rest_get_rate_limit_short_circuits_and_resumes_after_reset(monkeypatch):
    t0 = 1_790_000_000.0
    reset_at = t0 + 1800.0
    calls: list[list[str]] = []
    responses = [
        subprocess.CompletedProcess(
            [], 1,
            _http_response(
                "403 Forbidden",
                {
                    "X-RateLimit-Limit": "5000",
                    "X-RateLimit-Remaining": "0",
                    "X-RateLimit-Reset": str(int(reset_at)),
                    "X-RateLimit-Resource": "core",
                },
                '{"message": "API rate limit exceeded"}',
            ),
            "gh: API rate limit exceeded (HTTP 403)\n",
        ),
        subprocess.CompletedProcess(
            [], 0,
            _http_response(
                "200 OK",
                {
                    "X-RateLimit-Limit": "5000",
                    "X-RateLimit-Remaining": "4999",
                    "X-RateLimit-Reset": str(int(reset_at + 3600)),
                },
                '{"ok": true}',
            ),
            "",
        ),
    ]

    def fake_run(argv, **kwargs):
        calls.append(list(argv))
        return responses.pop(0)

    monkeypatch.setattr(github.subprocess, "run", fake_run)

    with pytest.raises(github.RateLimitError) as exc_info:
        github.rest_get("repos/o/r/issues", now=t0)
    assert exc_info.value.resource == "core"
    assert exc_info.value.reset_at == reset_at
    assert exc_info.value.limit == 5000
    assert github.format_utc_hm(reset_at) in str(exc_info.value)
    assert len(calls) == 1

    with pytest.raises(github.RateLimitError) as second:
        github.rest_get("repos/o/r/pulls", now=t0 + 600.0)
    assert second.value.reset_at == reset_at
    assert len(calls) == 1

    assert github.rest_get("repos/o/r/pulls", now=reset_at + 1.0) == {"ok": True}
    assert len(calls) == 2


def test_github_rate_limit_resolution_fallbacks_and_non_rate_limit_403(monkeypatch):
    t0 = 1_790_000_000.0
    calls: list[list[str]] = []

    def fake_run(argv, **kwargs):
        calls.append(list(argv))
        if argv == ["gh", "api", "rate_limit"]:
            return subprocess.CompletedProcess(
                argv, 0,
                json.dumps({
                    "resources": {
                        "core": {"limit": 5000, "remaining": 0, "reset": int(t0 + 900)},
                        "graphql": {"limit": 5000, "remaining": 4800, "reset": int(t0 + 1200)},
                    },
                }),
                "",
            )
        return subprocess.CompletedProcess(
            argv, 1,
            _http_response("403 Forbidden", {"X-RateLimit-Remaining": "4990"}, '{"message": "Resource not accessible"}'),
            "gh: Resource not accessible (HTTP 403)\n",
        )

    monkeypatch.setattr(github.subprocess, "run", fake_run)

    with pytest.raises(RuntimeError) as plain:
        github.rest_get("repos/o/r/secret", now=t0)
    assert not isinstance(plain.value, github.RateLimitError)

    retry_err = github.resolve_rate_limit_error(429, {"retry-after": "120"}, "too many requests", now=t0)
    assert retry_err.reset_at == t0 + 120.0
    assert calls == [["gh", "api", "-i", "repos/o/r/secret"]]

    fetched_err = github.resolve_rate_limit_error(None, {}, "gh: API rate limit exceeded", now=t0)
    assert fetched_err.reset_at == t0 + 900.0 and fetched_err.limit == 5000
    assert github.cached_rate_limit("graphql") is not None
    assert github.cached_rate_limit("graphql").remaining == 4800

    monkeypatch.setattr(
        github.subprocess, "run",
        lambda argv, **kwargs: subprocess.CompletedProcess(argv, 1, "", "offline"),
    )
    cached_err = github.resolve_rate_limit_error(None, {}, "gh: API rate limit exceeded", now=t0 + 10.0)
    assert cached_err.reset_at == t0 + 900.0
    fallback_err = github.resolve_rate_limit_error(
        None, {}, "gh: API rate limit exceeded", default_resource="search", now=t0 + 10.0,
    )
    assert fallback_err.reset_at == t0 + 70.0


def test_github_cached_graphql_and_cli_rate_limit_detection(monkeypatch):
    t0 = 1_790_000_000.0
    fetches = 0

    def ok_fetch():
        nonlocal fetches
        fetches += 1
        return subprocess.CompletedProcess([], 0, '[{"data": {"ok": 1}}]', "")

    assert github.cached_graphql("pr-waits:o/r", ok_fetch, ttl=30.0, now=t0) == [{"data": {"ok": 1}}]
    assert github.cached_graphql("pr-waits:o/r", ok_fetch, ttl=30.0, now=t0 + 10.0) == [{"data": {"ok": 1}}]
    assert fetches == 1

    with pytest.raises(RuntimeError) as err:
        github.cached_graphql(
            "pr-waits:o/other",
            lambda: subprocess.CompletedProcess([], 0, '[{"errors": [{"message": "Could not resolve"}]}]', ""),
            ttl=30.0,
            now=t0,
        )
    assert not isinstance(err.value, github.RateLimitError)

    monkeypatch.setattr(
        github.subprocess, "run",
        lambda argv, **kwargs: subprocess.CompletedProcess(
            argv, 0,
            json.dumps({"resources": {"graphql": {"limit": 5000, "remaining": 0, "reset": int(t0 + 600)}}}),
            "",
        ),
    )
    with pytest.raises(github.RateLimitError) as gql_err:
        github.cached_graphql(
            "pr-waits:o/r",
            lambda: subprocess.CompletedProcess(
                [], 0, '[{"errors": [{"type": "RATE_LIMITED", "message": "API rate limit exceeded"}]}]', "",
            ),
            ttl=0.0,
            now=t0 + 40.0,
        )
    assert gql_err.value.resource == "graphql" and gql_err.value.reset_at == t0 + 600.0

    with pytest.raises(github.RateLimitError):
        github.cached_graphql("pr-waits:o/new", ok_fetch, ttl=0.0, now=t0 + 50.0)
    assert fetches == 1

    github.check_cli_rate_limit(subprocess.CompletedProcess([], 1, "", "gh: HTTP 404 Not Found"), now=t0)
    with pytest.raises(github.RateLimitError):
        github.check_cli_rate_limit(
            subprocess.CompletedProcess([], 1, "", "gh: API rate limit exceeded for user ID 1 (HTTP 403)"),
            now=t0,
        )


def test_github_secondary_rate_limit_backs_off_shortly_and_ignores_hourly_reset(monkeypatch):
    t0 = 1_790_000_000.0
    rate_limit_fetches = 0

    def fake_run(argv, **kwargs):
        nonlocal rate_limit_fetches
        if list(argv) == ["gh", "api", "rate_limit"]:
            rate_limit_fetches += 1
            return subprocess.CompletedProcess(
                argv, 0,
                json.dumps({
                    "resources": {
                        "core": {"limit": 5000, "remaining": 4950, "reset": int(t0 + 3300)},
                    },
                }),
                "",
            )
        return subprocess.CompletedProcess(
            argv, 1,
            _http_response(
                "403 Forbidden",
                {
                    "X-RateLimit-Limit": "5000",
                    "X-RateLimit-Remaining": "4950",
                    "X-RateLimit-Reset": str(int(t0 + 3300)),
                    "X-RateLimit-Resource": "core",
                },
                '{"message": "You have exceeded a secondary rate limit"}',
            ),
            "gh: You have exceeded a secondary rate limit (HTTP 403)\n",
        )

    monkeypatch.setattr(github.subprocess, "run", fake_run)

    with pytest.raises(github.RateLimitError) as secondary:
        github.rest_get("repos/o/r/issues", now=t0)
    assert secondary.value.reset_at == t0 + 60.0
    assert secondary.value.limit == 5000
    assert rate_limit_fetches == 0
    cached = github.cached_rate_limit("core")
    assert cached is not None and cached.remaining == 0 and cached.reset_at == t0 + 60.0

    with_retry = github.resolve_rate_limit_error(
        403,
        {
            "X-RateLimit-Limit": "5000",
            "X-RateLimit-Remaining": "4950",
            "X-RateLimit-Reset": str(int(t0 + 3300)),
            "Retry-After": "90",
        },
        "secondary rate limit",
        now=t0 + 1.0,
    )
    assert with_retry.reset_at == t0 + 91.0
    assert rate_limit_fetches == 0

    cli_err = github.resolve_rate_limit_error(
        None, {}, "gh: You have exceeded a secondary rate limit", now=t0 + 2.0,
    )
    assert rate_limit_fetches == 1
    assert cli_err.limit == 5000
    assert cli_err.reset_at == t0 + 62.0


def test_github_cache_and_rate_limit_ignore_regressions_tolerate_oserror_and_prune(monkeypatch):
    t0 = 1_790_000_000.0
    github.write_cache("k", {"v": 2}, etag='"e2"', now=t0 + 10.0)
    github.write_cache("k", {"v": 1}, etag='"e1"', now=t0 + 5.0)
    entry = github.read_cache("k", ttl=60.0, now=t0 + 15.0)
    assert entry == github.CacheEntry(body={"v": 2}, etag='"e2"', fresh=True)

    github.record_rate_limit(github.RateLimit("core", 5000, 4900, t0 + 3600.0, t0 + 10.0))
    github.record_rate_limit(github.RateLimit("core", 5000, 4800, t0 + 3600.0, t0 + 5.0))
    assert github.cached_rate_limit("core").remaining == 4900
    github.record_rate_limit(github.RateLimit("core", 5000, 4950, t0 + 3600.0, t0 + 15.0))
    assert github.cached_rate_limit("core").remaining == 4900
    github.record_rate_limit(github.RateLimit("core", 5000, 4850, t0 + 3600.0, t0 + 20.0))
    assert github.cached_rate_limit("core").remaining == 4850
    github.record_rate_limit(github.RateLimit("core", 5000, 4999, t0 + 7200.0, t0 + 3605.0))
    assert github.cached_rate_limit("core").remaining == 4999

    cache_dir = github.state_root() / "cache"
    old_file = cache_dir / "stale-entry.json"
    old_file.write_text("{}", encoding="utf-8")
    old_mtime = time.time() - 15 * 86400.0
    os.utime(old_file, (old_mtime, old_mtime))
    marker = cache_dir / ".last-prune"
    if marker.exists():
        marker.unlink()
    github.write_cache("fresh-key", {"ok": True}, now=t0 + 30.0)
    assert not old_file.exists()
    assert github.read_cache("fresh-key", ttl=60.0, now=t0 + 35.0) is not None

    monkeypatch.setattr(github, "_atomic_write_json", lambda *args, **kwargs: (_ for _ in ()).throw(OSError("disk full")))
    monkeypatch.setattr(
        github.subprocess, "run",
        lambda argv, **kwargs: subprocess.CompletedProcess(
            argv, 0,
            _http_response(
                "200 OK",
                {
                    "ETag": '"ro"',
                    "X-RateLimit-Limit": "5000",
                    "X-RateLimit-Remaining": "4998",
                    "X-RateLimit-Reset": str(int(t0 + 7200)),
                },
                '{"ok": true}',
            ),
            "",
        ),
    )
    assert github.rest_get("repos/o/r/readonly", now=t0 + 3610.0) == {"ok": True}


def test_github_parse_int_unicode_abuse_detection_and_cached_null(monkeypatch):
    t0 = 1_790_000_000.0
    assert github._parse_int("²") is None
    assert github._parse_int(" 42 ") == 42
    assert github._parse_int("-5") == -5
    assert github._parse_int(True) is None

    monkeypatch.setattr(
        github.subprocess, "run",
        lambda argv, **kwargs: subprocess.CompletedProcess(argv, 1, "", "offline"),
    )
    with pytest.raises(github.RateLimitError) as abuse_err:
        github.check_cli_rate_limit(
            subprocess.CompletedProcess([], 1, "", "gh: You have triggered an abuse detection mechanism (HTTP 403)"),
            now=t0,
        )
    assert abuse_err.value.reset_at == t0 + 60.0

    assert github.read_cache("missing", ttl=60.0, now=t0) is None
    github.write_cache("null-key", None, etag='"n1"', now=t0)
    assert github.read_cache("null-key", ttl=60.0, now=t0 + 10.0) == github.CacheEntry(
        body=None, etag='"n1"', fresh=True,
    )


def test_github_rest_get_retries_transient_tls_timeout_and_reuses_unchanged_comment_page(monkeypatch):
    t0 = 1_790_000_000.0
    monkeypatch.setattr(github.time, "sleep", lambda _s: None)
    calls: list[list[str]] = []
    responses = [
        subprocess.CompletedProcess([], 1, "", 'Get "https://api.github.com/repos/o/r/issues/1/comments": net/http: TLS handshake timeout\n'),
        subprocess.CompletedProcess(
            [], 0,
            _http_response("200 OK", {"ETag": '"c1"'}, '[{"id": 1}, {"id": 2}]'),
            "",
        ),
    ]

    def fake_run(argv, **kwargs):
        calls.append(list(argv))
        return responses.pop(0)

    monkeypatch.setattr(github.subprocess, "run", fake_run)
    path = "repos/o/r/issues/1/comments?per_page=100&page=1"
    assert github.rest_get(path, ttl=0.0, now=t0) == [{"id": 1}, {"id": 2}]
    assert len(calls) == 2

    # Unchanged issue updated >60s before validated_at reuses the cached page without HTTP.
    quiet_issue = {"number": 1, "comments": 2, "updated_at": "2026-01-01T00:00:00Z"}
    assert github.cached_issue_comments_page("o/r", quiet_issue, 1, now=t0 + 10.0) == [{"id": 1}, {"id": 2}]
    # Changing comment count or advancing updated_at near validated_at invalidates the shortcut.
    assert github.cached_issue_comments_page("o/r", {**quiet_issue, "comments": 3}, 1, now=t0 + 10.0) is None
    recent_iso = datetime.fromtimestamp(t0 - 10.0, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert github.cached_issue_comments_page("o/r", {**quiet_issue, "updated_at": recent_iso}, 1, now=t0 + 10.0) is None

    # gh_records uses the same transient retry helper and does not retry permanent errors.
    gh_calls: list[list[str]] = []
    outcomes = [
        ValueError("gh failed: net/http: TLS handshake timeout"),
        [[{"number": 1}]],
    ]

    def fake_gh_json(arguments):
        gh_calls.append(list(arguments))
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(ding, "gh_json", fake_gh_json)
    assert ding.gh_records("repos/o/r/issues?state=open&per_page=100") == [{"number": 1}]
    assert len(gh_calls) == 2

    gh_calls.clear()

    def fail_404(arguments):
        gh_calls.append(list(arguments))
        raise ValueError("gh failed: HTTP 404")

    monkeypatch.setattr(ding, "gh_json", fail_404)
    with pytest.raises(ValueError, match="HTTP 404"):
        ding.gh_records("repos/o/r/issues?state=open&per_page=100")
    assert len(gh_calls) == 1


def test_watch_shares_normalized_poll_cache_across_watches_and_revalidates_after_settle(tmp_path, monkeypatch, capsys):
    loaded = config.Config(root=tmp_path, repo="o/r")
    monkeypatch.setattr(config, "load", lambda: loaded)
    monkeypatch.setattr(watch, "stale", lambda *args: [])
    monkeypatch.setattr(watch, "stalled_wakes", lambda *args: ([], set()))
    monkeypatch.setattr(watch, "idle", lambda *args: ([], {}))
    monkeypatch.setattr(watch, "unanswered_design", lambda *args: [])
    monkeypatch.setattr(watch, "unrouted_waits", lambda *args: [])
    monkeypatch.setattr(watch, "missing_waiters", lambda *args: [])
    monkeypatch.setattr(watch, "unread_roles", lambda *args: [])

    first_comment = {
        "id": 101,
        "issue_url": "https://api.github.com/repos/o/r/issues/12",
        "html_url": "https://github.com/o/r/issues/12#issuecomment-101",
        "created_at": "2026-10-28T10:30:00Z",
        "updated_at": "2026-10-28T10:30:00Z",
        "body": executor("Status: blocked\nWaiting on: Designer\nKey numbers: 1\nNext: wait"),
    }
    second_comment = {
        "id": 102,
        "issue_url": "https://api.github.com/repos/o/r/issues/12",
        "html_url": "https://github.com/o/r/issues/12#issuecomment-102",
        "created_at": "2026-10-28T10:31:00Z",
        "updated_at": "2026-10-28T10:31:00Z",
        "body": "User followup during settle",
    }
    phase = {"settled": False}
    gh_calls: list[list[str]] = []

    def fake_sleep(seconds):
        if seconds == 5:
            phase["settled"] = True

    def fake_run(argv, **kwargs):
        gh_calls.append(list(argv))
        path = argv[-1]
        has_etag = any(arg.startswith("If-None-Match:") for arg in argv)
        if "/issues/comments?" in path:
            assert "since=" not in path
            if phase["settled"] and has_etag:
                return subprocess.CompletedProcess(
                    argv, 0,
                    _http_response("200 OK", {"ETag": '"c2"'}, json.dumps([second_comment, first_comment])),
                    "",
                )
            if has_etag:
                return subprocess.CompletedProcess(
                    argv, 1,
                    _http_response("304 Not Modified", {"ETag": '"c1"'}),
                    "gh: HTTP 304\n",
                )
            return subprocess.CompletedProcess(
                argv, 0,
                _http_response("200 OK", {"ETag": '"c1"'}, json.dumps([first_comment])),
                "",
            )
        if has_etag:
            return subprocess.CompletedProcess(
                argv, 1,
                _http_response("304 Not Modified", {"ETag": '"empty"'}),
                "gh: HTTP 304\n",
            )
        return subprocess.CompletedProcess(
            argv, 0,
            _http_response("200 OK", {"ETag": '"empty"'}, "[]"),
            "",
        )

    monkeypatch.setattr(watch.time, "sleep", fake_sleep)
    monkeypatch.setattr(github.subprocess, "run", fake_run)

    role_state = tmp_path / "designer.json"
    assert ding.main([
        "watch", "--for", "Designer", "--state", str(role_state),
        "--since", "2026-10-28T10:00:00Z", "--interval", "60", "--settle", "0",
    ]) == 0
    assert "#12 Executor comment" in capsys.readouterr().out
    watch1_comment_calls = [c for c in gh_calls if "/issues/comments?" in c[-1]]
    assert len(watch1_comment_calls) == 2
    assert 'If-None-Match: "c1"' in watch1_comment_calls[1]

    gh_calls.clear()
    orch_state = tmp_path / "orch.json"
    assert ding.main([
        "watch", "--state", str(orch_state),
        "--since", "2026-10-28T09:00:00Z", "--interval", "60", "--settle", "5",
    ]) == 0
    out = capsys.readouterr().out
    assert "#12 User comment" in out and "User followup during settle" in out
    watch2_comment_calls = [c for c in gh_calls if "/issues/comments?" in c[-1]]
    assert len(watch2_comment_calls) == 1
    assert 'If-None-Match: "c1"' in watch2_comment_calls[0]


def test_watch_default_interval_revalidates_unchanged_listing_without_core_quota(role_settings, monkeypatch, capsys):
    monkeypatch.setattr(config, "load", lambda: role_settings)
    monkeypatch.setattr(watch, "pr_wakes", lambda *args: ([], {}))
    t0 = 1_790_000_000.0
    moment = t0
    calls = []
    remaining = 5000
    etag = None
    item = comment(30, executor("状态：进行中\n在等：总设计\n关键数字：1\n下一步：等"))

    def sleep(seconds):
        nonlocal moment
        moment += seconds

    def fake_run(argv, **kwargs):
        nonlocal remaining, etag
        assert len(calls) < 5, "expected the change at 90s to wake the watch"
        assert "/issues/comments?" in argv[-1]
        elapsed = moment - t0
        if etag is not None:
            assert f"If-None-Match: {etag}" in argv
        next_etag = '"v2"' if elapsed >= 90 else '"v1"'
        changed = etag != next_etag
        if changed:
            remaining -= 1
        etag = next_etag
        headers = {"ETag": etag, "X-RateLimit-Limit": "5000",
                   "X-RateLimit-Remaining": str(remaining), "X-RateLimit-Reset": str(int(t0 + 3600)),
                   "X-RateLimit-Resource": "core"}
        calls.append((elapsed, remaining))
        if changed:
            body = json.dumps([item] if elapsed >= 90 else [])
            return subprocess.CompletedProcess(argv, 0, _http_response("200 OK", headers, body), "")
        return subprocess.CompletedProcess(argv, 1, _http_response("304 Not Modified", headers), "gh: HTTP 304\n")

    monkeypatch.setattr(watch.time, "time", lambda: moment)
    monkeypatch.setattr(watch.time, "sleep", sleep)
    monkeypatch.setattr(github.subprocess, "run", fake_run)
    assert ding.main(["watch", "--for", "总设计", "--since", "2026-10-14T08:00:00Z", "--settle", "0"]) == 0
    assert calls == [(0, 4999), (30, 4999), (60, 4999), (90, 4998), (90, 4998)]
    assert github.cached_rate_limit("core").remaining == 4998
    assert capsys.readouterr().out.count("#30 执行者 comment") == 1


def test_watch_quiet_wake_revalidates_cached_comments_before_advancing_since(tmp_path, monkeypatch, capsys):
    loaded = config.Config(root=tmp_path, repo="o/r")
    monkeypatch.setattr(config, "load", lambda: loaded)
    monkeypatch.setattr(watch, "stale", lambda *args: [("2026-10-28T10:00:00Z", "#7 executor silent", 7)])
    monkeypatch.setattr(watch, "stalled_wakes", lambda *args: ([], set()))
    monkeypatch.setattr(watch, "idle", lambda *args: ([], {}))
    monkeypatch.setattr(watch, "unanswered_design", lambda *args: [])
    monkeypatch.setattr(watch, "unrouted_waits", lambda *args: [])
    monkeypatch.setattr(watch, "missing_waiters", lambda *args: [])
    monkeypatch.setattr(watch, "unread_roles", lambda *args: [])
    monkeypatch.setattr(watch, "pr_wakes", lambda *args: ([], {}))
    comments = "repos/o/r/issues/comments?sort=updated&direction=desc&per_page=100&page=1"
    # Another watch on this host cached the listing moments ago, before the user commented.
    github.write_cache(f"rest:{comments}", [], etag='"old"')
    late = {
        "id": 201,
        "issue_url": "https://api.github.com/repos/o/r/issues/12",
        "html_url": "https://github.com/o/r/issues/12#issuecomment-201",
        "created_at": "2026-10-28T10:31:00Z",
        "updated_at": "2026-10-28T10:31:00Z",
        "body": "User comment after the cached read",
    }
    calls: list[list[str]] = []

    def fake_run(argv, **kwargs):
        calls.append(list(argv))
        body = json.dumps([late]) if argv[-1] == comments else "[]"
        return subprocess.CompletedProcess(argv, 0, _http_response("200 OK", {"ETag": '"new"'}, body), "")

    monkeypatch.setattr(github.subprocess, "run", fake_run)
    state = tmp_path / "orch.json"
    assert ding.main(["watch", "--state", str(state), "--since", "2026-10-28T10:00:00Z",
                      "--interval", "60", "--settle", "0"]) == 0
    out = capsys.readouterr().out
    assert "#7 executor silent" in out and "User comment after the cached read" in out
    assert any(c[-1] == comments and 'If-None-Match: "old"' in c for c in calls)


def test_watch_sleeps_on_rate_limit_without_counting_errors(tmp_path, monkeypatch, capsys):
    loaded = config.Config(root=tmp_path, repo="o/r")
    monkeypatch.setattr(config, "load", lambda: loaded)
    monkeypatch.setattr(watch, "stale", lambda *args: [])
    monkeypatch.setattr(watch, "stalled_wakes", lambda *args: ([], set()))
    monkeypatch.setattr(watch, "idle", lambda *args: ([], {}))
    monkeypatch.setattr(watch, "unanswered_design", lambda *args: [])
    monkeypatch.setattr(watch, "unrouted_waits", lambda *args: [])
    monkeypatch.setattr(watch, "missing_waiters", lambda *args: [])
    monkeypatch.setattr(watch, "unread_roles", lambda *args: [])
    monkeypatch.setattr(watch, "rate_limit_jitter", lambda: 5.0)

    now_ts = [1_790_000_000.0]
    reset_at = now_ts[0] + 120.0
    slept: list[float] = []
    attempts = 0

    def fake_time():
        return now_ts[0]

    def fake_sleep(seconds):
        slept.append(seconds)
        if len(slept) > 5:
            raise AssertionError(f"watch did not wake after sleeping {slept}")
        now_ts[0] += seconds

    def fake_run(argv, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return subprocess.CompletedProcess(
                argv, 1,
                _http_response(
                    "403 Forbidden",
                    {
                        "X-RateLimit-Limit": "5000",
                        "X-RateLimit-Remaining": "0",
                        "X-RateLimit-Reset": str(int(reset_at)),
                    },
                    '{"message": "API rate limit exceeded"}',
                ),
                "gh: API rate limit exceeded (HTTP 403)\n",
            )
        if "/issues/comments?" in argv[-1]:
            return subprocess.CompletedProcess(
                argv, 0,
                _http_response(
                    "200 OK",
                    {"X-RateLimit-Limit": "5000", "X-RateLimit-Remaining": "4999",
                     "X-RateLimit-Reset": str(int(reset_at + 3600))},
                    json.dumps([{
                        "id": 301,
                        "issue_url": "https://api.github.com/repos/o/r/issues/5",
                        "html_url": "https://github.com/o/r/issues/5#issuecomment-301",
                        "created_at": "2026-10-28T10:05:00Z",
                        "updated_at": "2026-10-28T10:05:00Z",
                        "body": "User: @Designer recovered after reset",
                    }]),
                ),
                "",
            )
        return subprocess.CompletedProcess(argv, 0, _http_response("200 OK", {}, "[]"), "")

    monkeypatch.setattr(watch.time, "time", fake_time)
    monkeypatch.setattr(github.time, "time", fake_time)
    monkeypatch.setattr(watch.time, "sleep", fake_sleep)
    monkeypatch.setattr(github.subprocess, "run", fake_run)

    state = tmp_path / "rl.json"
    assert ding.main([
        "watch", "--for", "Designer", "--state", str(state),
        "--since", "2026-10-28T10:00:00Z", "--interval", "60", "--settle", "0", "--max-errors", "1",
    ]) == 0
    captured = capsys.readouterr()
    assert "#5 User comment" in captured.out and "recovered after reset" in captured.out
    assert f"GitHub core API rate limited until {github.format_utc_hm(reset_at)}" in captured.err
    assert "sleeping 125s before resuming\n" in captured.err
    assert "(inbox still active)" not in captured.err
    assert "poll failed" not in captured.err
    assert slept == [60.0, 60.0, 5.0, 0.0]
    assert sum(slept[:-1]) == 125.0


def test_watch_rate_limit_sleep_wakes_on_inbox_message(tmp_path, monkeypatch, capsys):
    import threading

    from dkitchen import inbox

    loaded = config.Config(root=tmp_path, repo="o/r")
    monkeypatch.setattr(config, "load", lambda: loaded)
    monkeypatch.setattr(watch, "INBOX_POLL_SECONDS", 0.05)
    monkeypatch.setattr(watch, "rate_limit_jitter", lambda: 2.0)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "rl-inbox-session")
    inbox_state = tmp_path / "rl-inbox.json"
    initial = json.dumps({"since": "2026-10-28T10:00:00Z", "seen": [], "stale": []})
    inbox_state.write_text(initial)

    future_reset = time.time() + 1800.0
    monkeypatch.setattr(
        watch, "collect",
        lambda *args, **kwargs: (_ for _ in ()).throw(github.RateLimitError("core", future_reset)),
    )

    def send_later():
        time.sleep(0.15)
        inbox.deliver("rl-inbox-session", "urgent peer ping", "Orchestrator")

    sender = threading.Thread(target=send_later, daemon=True)
    started = time.monotonic()
    sender.start()
    code = ding.main([
        "watch", "--for", "Designer", "--state", str(inbox_state),
        "--interval", "60", "--settle", "0", "--max-errors", "1",
    ])
    elapsed = time.monotonic() - started
    sender.join(timeout=2)
    captured = capsys.readouterr()
    assert code == 0
    assert elapsed < 1.0
    assert "urgent peer ping" in captured.out
    assert "(inbox still active)" in captured.err
    assert inbox_state.read_text() == initial


def test_watch_poll_deduplicates_open_issues_comments_events_issue_map_and_skips_closed_waiters(
    idle_ticket, monkeypatch,
):
    from dkitchen import inbox

    ticket = idle_ticket
    ticket.issues[0]["labels"] = [{"name": "status:active"}]
    ticket.issues[0]["updated_at"] = "2026-10-27T00:00:00Z"
    ticket.last["created_at"] = "2026-10-27T00:00:00Z"
    ticket.last["updated_at"] = "2026-10-27T00:00:00Z"
    ticket.last["body"] = executor(
        "Status: in progress\nWaiting on: UnknownTeam\nKey numbers: 1\nNext: wait",
    )
    ticket.panes = "worker-pane|0|python|4242\n"
    monkeypatch.setattr(
        ding, "registered_runs",
        lambda: [{"pid": 4242, "thread_id": "t-1", "cwd": str(ticket.config.root)}],
    )
    monkeypatch.setattr(ding, "run_state", lambda run: "running")
    monkeypatch.setattr(watch, "own_run", lambda run, cfg: True)

    issue_map_calls = 0

    def fake_issue_map(repo=None, *, raise_errors=False):
        nonlocal issue_map_calls
        issue_map_calls += 1
        return {"t-1": {999}}

    monkeypatch.setattr(ding, "issue_map", fake_issue_map)

    old_ns = time.time_ns() - int(45 * 60 * 1e9)
    monkeypatch.setattr(
        inbox, "sessions",
        lambda: [
            {"id": "open-sess", "kind": "claude", "ticket": "o/r#26", "stopped_ns": old_ns},
            {"id": "closed-sess", "kind": "claude", "ticket": "o/r#99", "stopped_ns": old_ns},
        ],
    )
    monkeypatch.setattr(inbox, "silent_minutes", lambda entry, moment: 45.0)

    calls: list[str] = []

    def fake_gh(path):
        calls.append(path)
        if "/issues?state=open&per_page=100" in path:
            return ticket.issues
        if "/issues/26/comments?" in path:
            return ticket.comments
        if "/issues/26/events?" in path:
            return []
        if "/pulls?state=open" in path:
            return []
        if "/issues/events?" in path:
            return []
        raise AssertionError(f"unexpected gh call: {path}")

    monkeypatch.setattr(watch, "gh", fake_gh)

    token = watch.RECENT.set({})
    try:
        watch.stale(ticket.config, "o/r", ticket.config.root, 6, set(), set())
        watch.stalled(ticket.config, "o/r", ticket.config.root, 48, set())
        watch.idle(ticket.config, "o/r", ticket.config.root, {}, set(), set())
        watch.unanswered_design(ticket.config, "o/r", set(), set())
        watch.unrouted_waits(ticket.config, "o/r", ticket.config.root, set(), set())
        watch.missing_waiters(ticket.config, "o/r", set(), set())
        watch.recent_events("o/r", "2026-10-28T11:00:00Z")
        watch.recent_events("o/r", "2026-10-28T09:00:00Z")
    finally:
        watch.RECENT.reset(token)

    assert len([p for p in calls if "/issues?state=open" in p]) == 1
    assert len([p for p in calls if "/issues/26/comments?" in p]) == 1
    assert not any("per_page=1&" in p for p in calls)
    assert len([p for p in calls if "/issues/26/events?" in p]) == 1
    assert not any("/issues/99" in p for p in calls)
    assert len([p for p in calls if "/issues/events?" in p]) == 1
    assert issue_map_calls == 1

    monkeypatch.setattr(
        watch, "gh",
        lambda path: (_ for _ in ()).throw(github.RateLimitError("core", time.time() + 60)),
    )
    with pytest.raises(github.RateLimitError):
        watch.missing_waiters(ticket.config, "o/r", set(), set())


def test_watch_persists_last_idle_at_and_last_stale_at_across_restarts(idle_ticket, monkeypatch):
    ticket = idle_ticket
    monkeypatch.setattr(config, "load", lambda: ticket.config)
    monkeypatch.setattr(watch.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(watch, "stalled_wakes", lambda *args: ([], set()))
    monkeypatch.setattr(watch, "unanswered_design", lambda *args: [])
    monkeypatch.setattr(watch, "unrouted_waits", lambda *args: [])
    monkeypatch.setattr(watch, "missing_waiters", lambda *args: [])
    monkeypatch.setattr(watch, "unread_roles", lambda *args: [])

    stale_runs, idle_runs = [], []
    monkeypatch.setattr(watch, "stale", lambda *args: stale_runs.append(ticket.clock.moment) or [])
    monkeypatch.setattr(watch, "idle", lambda *args: idle_runs.append(ticket.clock.moment) or ([], {}))
    monkeypatch.setattr(watch, "collect", lambda *args, **kwargs: [(watch.now(), f"ev-{ticket.clock.moment.isoformat()}", True)])

    path = ticket.config.root / "cadence.json"
    args = ["watch", "--state", str(path), "--interval", "60", "--stale-every", "3600", "--settle", "0"]

    assert ding.main(args) == 0
    saved = json.loads(path.read_text())
    assert saved["last_stale_at"] == "2026-10-28T12:00:00Z"
    assert saved["last_idle_at"] == "2026-10-28T12:00:00Z"
    assert len(stale_runs) == 1 and len(idle_runs) == 1

    ticket.clock.moment += timedelta(minutes=5)
    assert ding.main(args) == 0
    assert len(stale_runs) == 1 and len(idle_runs) == 1

    ticket.clock.moment += timedelta(minutes=11)
    assert ding.main(args) == 0
    assert len(stale_runs) == 1 and len(idle_runs) == 2

    ticket.clock.moment += timedelta(minutes=45)
    assert ding.main(args) == 0
    assert len(stale_runs) == 2 and len(idle_runs) == 3


def test_outside_comments_caches_issue_authors_across_polls(tmp_path, monkeypatch):
    loaded = settings(tmp_path, SPLIT)
    asked = fake_watch_github(monkeypatch, [
        (("org/code/issues/comments",), [code_comment(45, "First note.", login="alice", repo="org/code"),
                                         code_comment(46, "Foreign thread.", login="bob", repo="org/code")]),
        (("org/code/issues/45",), {"user": {"login": "me"}}),
        (("org/code/issues/46",), {"user": {"login": "carol"}}),
    ])
    first = watch.outside_comments(loaded, SINCE)
    assert len(first) == 1 and "org/code#45" in first[0][1]
    assert [p for p in asked if "org/code/issues/4" in p] == ["repos/org/code/issues/45", "repos/org/code/issues/46"]

    asked.clear()
    second = watch.outside_comments(loaded, SINCE)
    assert len(second) == 1 and "org/code#45" in second[0][1]
    assert not any("org/code/issues/4" in p for p in asked)


def test_ding_send_new_and_issue_map_report_github_rate_limit_reset(tmp_path, monkeypatch, capsys):
    loaded = config.Config(root=tmp_path, repo="o/r")
    monkeypatch.setattr(config, "load", lambda *args: loaded)
    monkeypatch.setattr(ding, "github_repository", lambda: "o/r")
    reset_at = time.time() + 900.0
    expected_hm = github.format_utc_hm(reset_at)
    github.record_rate_limit(github.RateLimit("core", 5000, 0, reset_at, time.time()))

    def fake_run(argv, **kwargs):
        if list(argv) == ["gh", "api", "rate_limit"]:
            return subprocess.CompletedProcess(
                argv, 0,
                json.dumps({"resources": {"core": {"limit": 5000, "remaining": 0, "reset": int(reset_at)}}}),
                "",
            )
        return subprocess.CompletedProcess(
            argv, 1, "", "gh: API rate limit exceeded for user ID 1 (HTTP 403)\n",
        )

    monkeypatch.setattr(ding.subprocess, "run", fake_run)
    monkeypatch.setattr(github.subprocess, "run", fake_run)

    assert ding.main(["send", "#42", "--message", "ping"]) == 1
    assert f"GitHub core API rate limited until {expected_hm}" in capsys.readouterr().err

    assert ding.main([
        "new", "--issue", "42", "--executor", "claude", "--cwd", str(tmp_path), "--message", "Start",
    ]) == 1
    assert f"GitHub core API rate limited until {expected_hm}" in capsys.readouterr().err

    assert ding.issue_map("o/r") == {}
    assert f"issue lookup failed: GitHub core API rate limited until {expected_hm}" in capsys.readouterr().err


def test_waits_prints_github_rate_limit_budget_on_stderr_without_changing_stdout(idle_ticket, monkeypatch, capsys):
    ticket = idle_ticket
    ticket.last["body"] = executor("Status: blocked\nWaiting on: Designer\nKey numbers: 1\nNext: wait")
    monkeypatch.setattr(config, "load", lambda: ticket.config)
    now_ts = time.time()
    reset_core = now_ts + 1800.0
    reset_gql = now_ts + 2400.0
    github.record_rate_limit(github.RateLimit("core", 5000, 4321, reset_core, now_ts))
    github.record_rate_limit(github.RateLimit("graphql", 5000, 4900, reset_gql, now_ts))

    assert ding.main(["waits"]) == 0
    captured = capsys.readouterr()
    assert "#26 waiting on Designer" in captured.out
    assert "GitHub core API:" not in captured.out
    assert (
        f"GitHub core API: 4321/5000 remaining (resets {github.format_utc_hm(reset_core)}); "
        f"graphql: 4900/5000 (resets {github.format_utc_hm(reset_gql)})"
    ) in captured.err

    assert ding.main(["waits", "--json"]) == 0
    captured_json = capsys.readouterr()
    items = json.loads(captured_json.out)
    assert len(items) == 1 and items[0]["ticket"] == 26
    assert f"GitHub core API: 4321/5000 remaining (resets {github.format_utc_hm(reset_core)})" in captured_json.err


def test_ding_gh_json_issue_view_rate_limit_uses_graphql_without_poisoning_core(monkeypatch):
    now_ts = time.time()
    core_reset = now_ts + 3600.0
    gql_reset = now_ts + 900.0
    github.record_rate_limit(github.RateLimit("core", 5000, 4900, core_reset, now_ts))

    def fake_run(argv, **kwargs):
        if list(argv) == ["gh", "api", "rate_limit"]:
            return subprocess.CompletedProcess(
                argv, 0,
                json.dumps({
                    "resources": {
                        "core": {"limit": 5000, "remaining": 4900, "reset": int(core_reset)},
                        "graphql": {"limit": 5000, "remaining": 0, "reset": int(gql_reset)},
                    },
                }),
                "",
            )
        return subprocess.CompletedProcess(
            argv, 1, "", "GraphQL: API rate limit already exceeded for user ID 1\n",
        )

    monkeypatch.setattr(ding.subprocess, "run", fake_run)
    monkeypatch.setattr(github.subprocess, "run", fake_run)

    with pytest.raises(github.RateLimitError) as exc_info:
        ding.gh_json(["issue", "view", "42", "--repo", "o/r", "--json", "comments"])
    assert exc_info.value.resource == "graphql"
    assert exc_info.value.reset_at == float(int(gql_reset))

    core = github.cached_rate_limit("core")
    gql = github.cached_rate_limit("graphql")
    assert core is not None and core.remaining == 4900
    assert gql is not None and gql.remaining == 0 and gql.reset_at == float(int(gql_reset))


def test_ding_board_status_ready_to_close_and_create_sub_issue_handle_rate_limit(tmp_path, monkeypatch, capsys):
    loaded = settings(tmp_path, 'repo = "o/r"\n[status]\nclose_ok = "close ok"\n')
    monkeypatch.setattr(ding, "github_repository", lambda: "o/r")
    reset_at = time.time() + 600.0
    rate_err = github.RateLimitError("graphql", reset_at, limit=5000)

    def raise_rate_limit(arguments):
        raise rate_err

    monkeypatch.setattr(ding, "gh_json", raise_rate_limit)
    assert ding.executor_comment_heads({THREAD: {42}}, loaded.status.fields) == {}
    assert "executor comment lookup failed for #42:" in capsys.readouterr().err

    assert ding.ready_to_close({THREAD: {42}}, loaded) == set()
    assert "ready-to-close lookup failed for #42:" in capsys.readouterr().err

    calls = []

    def create_then_limit(arguments):
        calls.append(arguments)
        if len(calls) == 1:
            return {"number": 77, "id": 7700}
        raise github.RateLimitError("core", reset_at, limit=5000)

    monkeypatch.setattr(ding, "gh_json", create_then_limit)
    with pytest.raises(ValueError) as exc_info:
        ding.create_sub_issue("o/r", 10, "Child", "Body")
    message = str(exc_info.value)
    assert "opened #77" in message and "attach it to #10" in message and "--issue 77" in message
    assert "GitHub core API rate limited until" in message


def test_pr_waits_records_graphql_rate_limit_and_does_not_cache_moved_head(review_pr, monkeypatch):
    ticket = review_pr
    calls = []
    moved_head = {"active": True}

    def fake_call(settings_arg, *args):
        calls.append(args)
        pr = {
            "number": 7, "state": "OPEN", "isDraft": False,
            "baseRefName": "main", "headRefOid": "new999",
            "updatedAt": "2026-10-28T10:00:00Z", "url": "https://github.com/o/r/pull/7",
            "labels": {"nodes": [], "pageInfo": {"hasNextPage": False}},
            "commits": {"nodes": [{"commit": {
                "oid": "old111" if moved_head["active"] else "new999",
                "statusCheckRollup": {"contexts": {"nodes": [], "pageInfo": {"hasNextPage": False}}},
            }}]},
        }
        payload = [{
            "data": {
                "rateLimit": {"limit": 5000, "remaining": 4987, "resetAt": "2026-10-28T13:00:00Z"},
                "repository": {
                    "defaultBranchRef": {"name": "main"},
                    "pullRequests": {"nodes": [pr], "pageInfo": {"hasNextPage": False, "endCursor": None}},
                },
            },
        }]
        return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr(orchestrate, "call", fake_call)

    with watch.poll_scope(60.0), pytest.raises(RuntimeError, match="HEAD moved"):
        watch.pr_waits(ticket.config, "o/r", set())
    assert github.read_cache("graphql:pr-waits:o/r", ttl=60.0) is None
    gql = github.cached_rate_limit("graphql")
    assert gql is not None and gql.limit == 5000 and gql.remaining == 4987 and gql.format_reset() == "13:00Z"

    moved_head["active"] = False
    with watch.poll_scope(60.0):
        found = watch.pr_waits(ticket.config, "o/r", set())
    assert len(found) == 1 and found[0]["head"] == "new999"
    assert len(calls) == 2
    assert github.read_cache("graphql:pr-waits:o/r", ttl=60.0) is not None


def test_waits_omits_expired_rate_limit_snapshots(idle_ticket, monkeypatch, capsys):
    ticket = idle_ticket
    ticket.last["body"] = executor("Status: blocked\nWaiting on: Designer\nKey numbers: 1\nNext: wait")
    monkeypatch.setattr(config, "load", lambda: ticket.config)
    now_ts = time.time()

    github.record_rate_limit(github.RateLimit("core", 5000, 100, now_ts - 60.0, now_ts - 120.0))
    github.record_rate_limit(github.RateLimit("graphql", 5000, 200, now_ts - 60.0, now_ts - 120.0))
    assert ding.main(["waits"]) == 0
    assert capsys.readouterr().err == ""

    github.record_rate_limit(github.RateLimit("core", 5000, 4500, now_ts + 1800.0, now_ts))
    assert ding.main(["waits"]) == 0
    err = capsys.readouterr().err
    assert "GitHub core API: 4500/5000 remaining" in err
    assert "graphql" not in err


def test_next_due_handles_inf_naive_non_string_and_settle_drift(idle_ticket, monkeypatch):
    assert watch.next_due("2026-10-28T12:00:00Z", float("inf")) == float("inf")
    assert watch.next_due(None, float("inf")) == float("inf")
    assert watch.next_due("2026-10-28T12:00:00", 900.0) == 0.0
    assert watch.next_due(12345, 900.0) == 0.0
    assert watch.next_due("not-a-timestamp", 900.0) == 0.0
    assert watch.next_due("2026-10-28T12:00:00Z", 0.0) == 0.0
    assert watch.next_due("2026-10-28T12:00:00Z", -10.0) == 0.0

    ticket = idle_ticket
    monkeypatch.setattr(config, "load", lambda: ticket.config)
    monkeypatch.setattr(watch, "stale", lambda *args: [])
    monkeypatch.setattr(watch, "stalled_wakes", lambda *args: ([], set()))
    monkeypatch.setattr(watch, "idle", lambda *args: ([], {}))
    monkeypatch.setattr(watch, "unanswered_design", lambda *args: [])
    monkeypatch.setattr(watch, "unrouted_waits", lambda *args: [])
    monkeypatch.setattr(watch, "missing_waiters", lambda *args: [])
    monkeypatch.setattr(watch, "unread_roles", lambda *args: [])
    monkeypatch.setattr(watch, "collect", lambda *args, **kwargs: [(watch.now(), "event", True)])
    monkeypatch.setattr(watch.time, "sleep", lambda seconds: setattr(ticket.clock, "moment", ticket.clock.moment + timedelta(seconds=seconds)))

    state = ticket.config.root / "settle-drift.json"
    assert ding.main(["watch", "--state", str(state), "--interval", "60", "--stale-every", "3600", "--settle", "300"]) == 0
    saved = json.loads(state.read_text())
    assert saved["since"] == "2026-10-28T12:05:00Z"
    assert saved["last_stale_at"] == "2026-10-28T12:00:00Z"
    assert saved["last_idle_at"] == "2026-10-28T12:00:00Z"


def test_role_handover_interrupts_long_rate_limit_sleep(tmp_path, monkeypatch, capsys):
    take_role(tmp_path, monkeypatch, FIRST)
    loaded = settings(tmp_path, ROLE_CONFIG)
    monkeypatch.setattr(watch, "rate_limit_jitter", lambda: 5.0)
    monkeypatch.setattr(watch, "pr_wakes", lambda *args: ([], {}))
    monkeypatch.setattr(
        watch, "collect",
        lambda *args, **kwargs: (_ for _ in ()).throw(github.RateLimitError("core", time.time() + 1800.0)),
    )

    slept: list[float] = []

    def fake_sleep(seconds):
        slept.append(seconds)
        if len(slept) == 1:
            take_role(tmp_path, monkeypatch, SECOND)
            as_session(monkeypatch, FIRST)

    monkeypatch.setattr(watch.time, "sleep", fake_sleep)
    state_path = tmp_path / "handover.json"
    initial = json.dumps({"since": "2026-10-28T10:00:00Z", "seen": [], "stale": []})
    state_path.write_text(initial)

    args = SimpleNamespace(
        state=state_path, checkout=None, since=None, skip_issue=[], role="总设计",
        interval=60, settle=0, stale_hours=6, stale_every=3600, max_errors=1, stalled_hours=48,
    )
    assert watch.watch(args, loaded) == 3
    assert sum(slept) == 60.0
    assert f"role 总设计师 is held by {SECOND} since" in capsys.readouterr().out
    assert state_path.read_text() == initial


def test_tmux_issues_propagates_rate_limit_error(launched_job, kitchen, monkeypatch):
    pane = launched_job()
    now_ts = time.time()
    reset_at = now_ts + 600.0

    github.record_rate_limit(github.RateLimit("core", 5000, 0, reset_at, now_ts))
    with pytest.raises(github.RateLimitError) as preflight:
        watch.tmux_issues(pane, config.Config(root=kitchen), "o/r")
    assert preflight.value.resource == "core" and preflight.value.reset_at == reset_at
    assert launched_job.lookups == []

    github._rate_limit_path("core").unlink()
    monkeypatch.setattr(
        ding, "gh_records",
        lambda resource: (_ for _ in ()).throw(github.RateLimitError("core", reset_at, limit=5000))
        if github.record_rate_limit(github.RateLimit("core", 5000, 0, reset_at, now_ts)) is None
        else [],
    )
    with pytest.raises(github.RateLimitError) as post_lookup:
        watch.tmux_issues(pane, config.Config(root=kitchen), "o/r")
    assert post_lookup.value.resource == "core" and post_lookup.value.reset_at == reset_at


def test_background_watch_cannot_create_initial_state_after_handoff(tmp_path, monkeypatch):
    from dkitchen import roles
    monkeypatch.setattr(config, "load", lambda: config.Config(root=tmp_path, repo="o/r"))
    monkeypatch.setattr(watch.inbox, "current_session", lambda: ("codex", FIRST))
    current = {"kind": "codex", "id": FIRST, "generation": 1}
    monkeypatch.setattr(roles, "holder", lambda *a: current)

    def handoff():
        current.update(id=SECOND, generation=2)
        return "2026-01-02T00:00:00Z"

    monkeypatch.setattr(watch, "now", handoff)
    state = tmp_path / "watch.json"
    assert ding.main(["watch", "--background", "--watch-worker", "--for", "Designer",
                      "--state", str(state), "--since", "2026-01-01T00:00:00Z"]) == watch.ROLE_MOVED
    assert not state.exists()


@pytest.mark.parametrize("first", [True, False])
def test_codex_watch_drops_in_flight_batch_on_handoff(tmp_path, monkeypatch, first):
    from dkitchen import roles
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setattr(config, "load", lambda: config.Config(root=tmp_path, repo="o/r"))
    monkeypatch.setattr(watch, "pr_wakes", lambda *a: ([], {}))
    monkeypatch.setattr(watch.inbox, "current_session", lambda: ("codex", FIRST))
    current = {"kind": "codex", "id": FIRST}
    monkeypatch.setattr(roles, "holder", lambda *a: current)

    def transfer(*args, **kwargs):
        current["id"] = SECOND
        return [(watch.now(), "pending", True)]

    monkeypatch.setattr(watch, "collect", transfer)
    state = tmp_path / "watch.json"
    since = "2026-01-01T00:00:00Z"
    if not first:
        state.write_text(json.dumps({"since": since, "seen": [], "stale": []}))
        previous = state.read_bytes()
    assert ding.main(["watch", "--background", "--watch-worker", "--for", "Designer",
                      "--state", str(state), "--since", since, "--settle", "0"]) == watch.ROLE_MOVED
    assert json.loads(state.read_text()) == ({"since": since, "labels_since": since, "seen": [], "stale": []}
                                             if first else json.loads(previous))


def test_live_runs_skips_dead_pids_before_main_checkout_and_caches_within_poll(tmp_path, monkeypatch):
    kitchen = tmp_path / "kitchen"
    worktree = tmp_path / "wt"
    kitchen.mkdir()
    worktree.mkdir()
    cfg = config.Config(root=kitchen, repo="o/r")

    checked: list[Path] = []
    monkeypatch.setattr(watch.kitchens, "main_checkout", lambda path: checked.append(path) or kitchen)
    monkeypatch.setattr(ding, "run_state", lambda run: "running")

    def fake_kill(pid, sig):
        if pid == 1001:
            raise ProcessLookupError
        if pid == 1003:
            raise PermissionError

    monkeypatch.setattr(watch.os, "kill", fake_kill)
    runs = [
        {"run_id": "dead", "pid": 1001, "cwd": str(tmp_path / "dead-wt")},
        {"run_id": "alive-1", "pid": 1002, "cwd": str(worktree)},
        {"run_id": "alive-perm", "pid": 1003, "cwd": str(worktree)},
    ]

    with watch.poll_scope():
        alive = watch.live_runs(runs, cfg)
        assert [run["run_id"] for run in alive] == ["alive-1", "alive-perm"]
        assert tmp_path / "dead-wt" not in checked
        assert checked == [worktree, kitchen]

    with watch.poll_scope():
        assert len(watch.live_runs(runs, cfg)) == 2
        assert checked == [worktree, kitchen, worktree, kitchen]


def test_board_output_and_tmux_panes_cache_within_poll_scope_and_pass_no_head(idle_ticket, monkeypatch):
    ticket = idle_ticket
    ticket.issues[0]["updated_at"] = "2026-10-27T00:00:00Z"
    ticket.last["created_at"] = "2026-10-27T00:00:00Z"
    ticket.last["updated_at"] = "2026-10-27T00:00:00Z"
    ticket.last["body"] = executor("Status: in progress\nWaiting on: UnknownTeam\nKey numbers: 1\nNext: wait")

    board_calls: list[list[str]] = []
    tmux_calls: list[list[str]] = []
    monkeypatch.setattr(watch, "board_output", ticket.board_reader)
    monkeypatch.setattr(watch, "tmux_panes", ticket.tmux_reader)

    def fake_run(argv, **kwargs):
        if "board" in argv:
            board_calls.append(list(argv))
            assert "--no-head" in argv and "--no-issue-lookup" in argv
            return SimpleNamespace(returncode=0, stdout=ticket.board, stderr="")
        if argv[0] == "tmux":
            tmux_calls.append(list(argv))
            return SimpleNamespace(returncode=0, stdout=ticket.panes, stderr="")
        raise AssertionError(f"unexpected subprocess: {argv}")

    monkeypatch.setattr(watch.subprocess, "run", fake_run)

    # Outside poll_scope, direct calls do not cache across invocations.
    assert watch.board_output(ticket.config.root) == ticket.board
    assert watch.board_output(ticket.config.root) == ticket.board
    assert watch.tmux_panes() == ticket.panes
    assert watch.tmux_panes() == ticket.panes
    assert len(board_calls) == 2 and len(tmux_calls) == 2

    board_calls.clear()
    tmux_calls.clear()
    with watch.poll_scope():
        watch.stale(ticket.config, "o/r", ticket.config.root, 6, set(), set())
        watch.stalled(ticket.config, "o/r", ticket.config.root, 48, set())
        watch.idle(ticket.config, "o/r", ticket.config.root, {}, set(), set())
        watch.unrouted_waits(ticket.config, "o/r", ticket.config.root, set(), set())
    assert len(board_calls) == 1 and len(tmux_calls) == 1


def test_collect_and_stale_prefetch_populate_recent_and_preserve_order(tmp_path, monkeypatch):
    import threading
    cfg = config.Config(root=tmp_path, repo="o/r")
    collect_barrier = threading.Barrier(2, timeout=2.0)
    stale_barrier = threading.Barrier(2, timeout=2.0)

    def fake_gh(path):
        if "/issues/comments?" in path or "/issues/events?" in path:
            collect_barrier.wait()
        if "/issues/2/comments?" in path or "/issues/3/comments?" in path:
            stale_barrier.wait()
        if "/issues?state=open&labels=" in path:
            return []
        if "/issues/comments?" in path:
            return [{
                "id": 10, "issue_url": "https://api.github.com/repos/o/r/issues/2",
                "html_url": "https://github.com/o/r/issues/2#issuecomment-10",
                "created_at": "2026-10-28T11:00:00Z", "updated_at": "2026-10-28T11:00:00Z",
                "body": "User: please check",
            }]
        if "/issues/events?" in path:
            return []
        if "/pulls?state=all" in path:
            return []
        if "/issues?state=open&per_page=100" in path:
            return [
                {"number": 2, "comments": 1, "updated_at": "2026-10-27T00:00:00Z", "labels": []},
                {"number": 3, "comments": 1, "updated_at": "2026-10-27T00:00:00Z", "labels": []},
            ]
        if "/issues/2/comments?" in path:
            return [{"id": 21, "created_at": "2026-10-27T00:00:00Z", "html_url": "https://github.com/o/r/issues/2#c21",
                     "body": executor("Status: in progress\nWaiting on: none\nKey numbers: 1\nNext: run")}]
        if "/issues/3/comments?" in path:
            return [{"id": 31, "created_at": "2026-10-27T00:00:00Z", "html_url": "https://github.com/o/r/issues/3#c31",
                     "body": executor("Status: in progress\nWaiting on: none\nKey numbers: 2\nNext: run")}]
        raise AssertionError(path)

    monkeypatch.setattr(watch, "gh", fake_gh)
    monkeypatch.setattr(watch, "board_output", lambda checkout: "")
    monkeypatch.setattr(watch, "tmux_panes", lambda: "")

    with watch.poll_scope():
        found = watch.collect(cfg, "o/r", "2026-10-28T10:00:00Z", "2026-10-28T10:00:00Z", set(), set())
        stale_found = watch.stale(cfg, "o/r", tmp_path, 6, set(), set())
        assert ("gh", "repos/o/r/issues/2/comments?per_page=100&page=1") in watch.RECENT.get()
        assert ("gh", "repos/o/r/issues/3/comments?per_page=100&page=1") in watch.RECENT.get()

    assert len(found) == 1 and "#2 User comment" in found[0][1]
    assert [item[2] for item in stale_found] == [21, 31]


def test_prefetch_prioritizes_rate_limit_error_over_generic_error(monkeypatch):
    from dkitchen import github

    def fake_gh(path):
        if path.endswith("p1") or "/issues/1/" in path:
            raise RuntimeError("generic failure")
        raise github.RateLimitError("core", 9999999999.0, 0, 5000, "rate limited")

    monkeypatch.setattr(watch, "gh", fake_gh)
    monkeypatch.setattr(github, "cached_issue_comments_page", lambda *a: None)

    with watch.poll_scope():
        with pytest.raises(github.RateLimitError):
            watch._prefetch_gh_paths(["repos/o/r/p1", "repos/o/r/p2"])
    with watch.poll_scope():
        with pytest.raises(github.RateLimitError):
            watch._prefetch_comment_pages("o/r", [({"number": 1, "updated_at": ""}, 1), ({"number": 2, "updated_at": ""}, 1)])


def test_refs_source_caches_bytes_lines_and_batches_git_reads(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    run_git(repo, "init", "-q")
    run_git(repo, "config", "user.email", "a@b.c")
    run_git(repo, "config", "user.name", "a")
    (repo / "a.py").write_text("def alpha():\n    return 1\n", encoding="utf-8")
    (repo / "b.py").write_text("class Beta:\n    pass\n", encoding="utf-8")
    run_git(repo, "add", "a.py", "b.py")
    run_git(repo, "commit", "-q", "-m", "init")

    digest_a = hashlib.sha256((repo / "a.py").read_bytes()).hexdigest()
    digest_b = hashlib.sha256((repo / "b.py").read_bytes()).hexdigest()
    draft = (
        f"`a.py:1` defines `alpha`, `a.py:2` in `alpha`, `a.py` sha256 `{digest_a[:8]}…{digest_a[-4:]}`\n"
        f"`b.py:1` defines `Beta`, `b.py:2` in `Beta`, `b.py` sha256 `{digest_b[:8]}…{digest_b[-4:]}`\n"
    )

    source = refs.Source("HEAD", None, repo)
    popens: list[tuple[list[str], dict]] = []
    runs: list[list[str]] = []
    real_popen = refs.subprocess.Popen
    real_run = refs.subprocess.run

    def spy_popen(argv, *args, **kwargs):
        popens.append((list(argv), dict(kwargs)))
        return real_popen(argv, *args, **kwargs)

    def spy_run(argv, *args, **kwargs):
        runs.append(list(argv))
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr(refs.subprocess, "Popen", spy_popen)
    monkeypatch.setattr(refs.subprocess, "run", spy_run)

    findings, notes, checked = refs.check(draft, source, 0)
    assert (findings, notes, checked) == ([], [], 6)
    assert len(popens) == 1 and popens[0][0][-2:] == ["cat-file", "--batch"]
    assert popens[0][1].get("stderr") == subprocess.DEVNULL
    assert runs == []
    assert source._batch is None

    # Repeated reads hit cache without spawning git again.
    assert source.read("a.py") == (repo / "a.py").read_bytes()
    assert source.lines("b.py") == ["class Beta:", "    pass"]
    assert len(popens) == 1 and runs == []

    # Missing git path raises CalledProcessError cleanly.
    with refs.Source("HEAD", None, repo) as missing_source:
        with pytest.raises(subprocess.CalledProcessError):
            missing_source.read("does_not_exist.py")

    # Broken pipe / Popen failure on `git cat-file` falls back cleanly to `git show`.
    def fail_cat_file(argv, *args, **kwargs):
        if "cat-file" in argv:
            raise OSError("pipe failed")
        return real_popen(argv, *args, **kwargs)

    monkeypatch.setattr(refs.subprocess, "Popen", fail_cat_file)
    with refs.Source("HEAD", None, repo) as fallback_source:
        assert fallback_source.read("a.py") == (repo / "a.py").read_bytes()
    assert any("show" in argv for argv in runs)

    # Directory-root mode caches bytes and lines across repeated reads.
    fs_source = refs.Source("HEAD", repo)
    first_lines = fs_source.lines("a.py")
    (repo / "a.py").write_text("changed\n", encoding="utf-8")
    assert fs_source.lines("a.py") is first_lines
    assert fs_source.read("a.py") == b"def alpha():\n    return 1\n"


def test_refs_github_rest_get_404_410_caching_and_prefetch(tree, monkeypatch):
    seen_rest: list[tuple[str, float]] = []

    def fake_rest_get(path, *, ttl=0.0, **kwargs):
        seen_rest.append((path, ttl))
        if path.endswith("/404"):
            raise RuntimeError("gh: Not Found (HTTP 404)")
        if path.endswith("/410"):
            raise RuntimeError("gh: Gone (HTTP 410)")
        if path.endswith("/500"):
            raise RuntimeError("gh: Internal Server Error (HTTP 500)")
        if path.endswith("/429"):
            raise github.RateLimitError("core", 9999999999.0, 0, 5000, "rate limited")
        return {"number": 1}

    monkeypatch.setattr(github, "rest_get", fake_rest_get)
    assert refs.github_api("repos/o/r/issues/1") == {"number": 1}
    assert refs.github_api("repos/o/r/issues/404") is None
    assert refs.github_api("repos/o/r/issues/410") is None
    with pytest.raises(RuntimeError, match="HTTP 500"):
        refs.github_api("repos/o/r/issues/500")
    with pytest.raises(github.RateLimitError):
        refs.github_api("repos/o/r/issues/429")
    assert all(ttl == 0.0 for _, ttl in seen_rest)

    # Prefetch fetches distinct refs concurrently, deduplicates, and preserves exact output order.
    barrier = threading.Barrier(2, timeout=2.0)
    calls: list[str] = []
    lock = threading.Lock()
    fail_30 = True

    def concurrent_api(path):
        with lock:
            calls.append(path)
        if path in {"repos/o/r/issues/10", "repos/o/r/issues/20"}:
            barrier.wait()
        if path == "repos/o/r/issues/10":
            return {"number": 10}
        if path == "repos/o/r/issues/20":
            return None
        if path == "repos/o/r/issues/30":
            if fail_30:
                raise RuntimeError("HTTP 502")
            return {"number": 30}
        raise AssertionError(f"unexpected path: {path}")

    gh = refs.GitHub("o/r", api=concurrent_api)
    draft = "First #20 then #10 then #30 then #20 again and #30 again"
    findings, notes, checked = refs.check(draft, refs.Source("HEAD", tree), 0, gh)
    assert findings == [
        "line 1 ticket #20: o/r#20 does not exist",
        "line 1 ticket #20: o/r#20 does not exist",
    ]
    assert notes == [
        "line 1 ticket #30: not checked (HTTP 502)",
        "line 1 ticket #30: not checked (HTTP 502)",
    ]
    assert checked == 3
    assert sorted(calls) == ["repos/o/r/issues/10", "repos/o/r/issues/20", "repos/o/r/issues/30"]
    assert gh._errors == {}

    # A subsequent draft using the same GitHub helper retries previously transient errors.
    fail_30 = False
    findings2, notes2, checked2 = refs.check("Second draft cites #30 and #10", refs.Source("HEAD", tree), 0, gh)
    assert (findings2, notes2, checked2) == ([], [], 2)
    assert calls.count("repos/o/r/issues/30") == 2
    assert calls.count("repos/o/r/issues/10") == 1


def test_orchestrate_since_parallel_checks_multi_ticket_and_default_branch_cache(tmp_path, monkeypatch):
    loaded = settings(tmp_path, 'repo = "o/r"\n[merge]\nrequired_checks = ["ci"]\nreview_check = "review"\n'
                                '[rule]\nsignatures = ["Designer: "]\ntype_label = "Type"\n'
                                'types = ["actionable", "record"]\n')

    # 1. rule.comments_of includes encoded since= only when provided.
    rule_calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(rule, "call", lambda cfg, *args: (
        rule_calls.append(args) or SimpleNamespace(returncode=0, stdout="[[]]", stderr="")
    ))
    assert rule.comments_of(loaded, "o/r", 42) == []
    assert rule.comments_of(loaded, "o/r", 42, since="2026-12-07T21:31:31Z") == []
    assert rule_calls[0][-1] == "repos/o/r/issues/42/comments?per_page=100"
    assert rule_calls[1][-1] == "repos/o/r/issues/42/comments?since=2026-12-07T21%3A31%3A31Z&per_page=100"

    # 2. head_checks runs check-runs and status concurrently on daemon threads without ThreadPoolExecutor.
    check_barrier = threading.Barrier(2, timeout=2.0)
    daemons: list[bool] = []

    def parallel_checks(cfg, *args):
        daemons.append(threading.current_thread().daemon)
        check_barrier.wait()
        if "check-runs" in args[-1]:
            return SimpleNamespace(returncode=0, stdout=json.dumps([{"check_runs": [check_run()]}]), stderr="")
        return SimpleNamespace(returncode=0, stdout=json.dumps([{"sha": "abc123", "statuses": [
            {"context": "review", "state": "success", "target_url": "https://r", "updated_at": "2026-12-07T21:31:31Z"}
        ]}]), stderr="")

    with monkeypatch.context() as scoped:
        scoped.setattr(orchestrate, "call", parallel_checks)
        scoped.setattr(orchestrate, "ThreadPoolExecutor", lambda *a, **kw: pytest.fail("must not use ThreadPoolExecutor"))
        timestamps: dict[str, str] = {}
        checks = orchestrate.head_checks(loaded, "o/r", "abc123", timestamps=timestamps)
        assert checks["ci"] == [("success", "https://checks/1")]
        assert checks["review"] == [("success", "https://r")]
        assert timestamps == {"review": "2026-12-07T21:31:31Z"}
        assert daemons == [True, True]

        # Slot-0 exception wins deterministically over slot-1 exception in head_checks.
        def slot_error_checks(cfg, *args):
            if "check-runs" in args[-1]:
                time.sleep(0.03)
                raise OSError("slot-0 failure")
            raise RuntimeError("slot-1 failure")

        scoped.setattr(orchestrate, "call", slot_error_checks)
        with pytest.raises(OSError, match="slot-0 failure"):
            orchestrate.head_checks(loaded, "o/r", "abc123")

    # 3. _check_hold_and_rulings parallelizes multi-ticket hold & ruling checks with deterministic order + since=.
    hold_barrier = threading.Barrier(2, timeout=2.0)
    ruling_barrier = threading.Barrier(2, timeout=2.0)
    comment_queries: list[str] = []
    lock = threading.Lock()
    reviewed_at = "2026-12-07T21:31:31Z"
    pr = {"labels": [], "body": "Closes #10, #20"}

    def parallel_hold_fail(cfg, *args):
        hold_barrier.wait()
        if args[-1].endswith("/10"):
            time.sleep(0.05)  # slower, but #10 must still win deterministically over #20
            return SimpleNamespace(returncode=0, stdout=json.dumps({"labels": [{"name": "hold-merge"}]}), stderr="")
        return SimpleNamespace(returncode=0, stdout=json.dumps({"labels": [{"name": "hold-merge"}]}), stderr="")

    monkeypatch.setattr(orchestrate, "call", parallel_hold_fail)
    refusal = orchestrate._check_hold_and_rulings(loaded, "o/r", pr, reviewed_at)
    assert refusal is not None and "linked ticket #10 carries hold label" in refusal

    def parallel_ruling_fail(cfg, *args):
        if "/comments" in args[-1]:
            with lock:
                comment_queries.append(args[-1])
            ruling_barrier.wait()
            if "/10/comments" in args[-1]:
                time.sleep(0.05)
                payload = [[{"created_at": "2026-12-07T21:32:00Z", "html_url": "https://r/10",
                             "body": "Designer: fix 10\nType: actionable\nnow"}]]
                return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")
            payload = [[{"created_at": "2026-12-07T21:32:00Z", "html_url": "https://r/20",
                         "body": "Designer: fix 20\nType: actionable\nnow"}]]
            return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")
        return SimpleNamespace(returncode=0, stdout='{"labels":[]}', stderr="")

    monkeypatch.setattr(orchestrate, "call", parallel_ruling_fail)
    monkeypatch.setattr(rule, "call", parallel_ruling_fail)
    refusal = orchestrate._check_hold_and_rulings(loaded, "o/r", pr, reviewed_at)
    assert refusal is not None and "linked ticket #10 has 1 post-review actionable ruling" in refusal
    assert len(comment_queries) == 2
    assert all("since=2026-12-07T21%3A31%3A31Z&per_page=100" in q for q in comment_queries)

    # 4. default_branch routes through github.rest_get(ttl=0.0) when orchestrate.call is unpatched.
    monkeypatch.setattr(orchestrate, "call", orchestrate._DEFAULT_CALL)
    rest_calls: list[tuple[str, float]] = []
    monkeypatch.setattr(github, "rest_get", lambda path, *, ttl=0.0, **kw: (
        rest_calls.append((path, ttl)) or {"default_branch": "develop"}
    ))
    assert orchestrate.default_branch(loaded, "o/r") == "develop"
    assert rest_calls == [("repos/o/r", 0.0)]


def test_outbound_pushed_branch_single_rev_parse_and_ticket_texts_parallel(tmp_path, monkeypatch):
    from dkitchen import outbound

    # 1. pushed_branch uses a single `git rev-parse HEAD --abbrev-ref HEAD` call.
    origin = tmp_path / "origin.git"
    work = tmp_path / "work"
    origin.mkdir()
    work.mkdir()
    run_git(origin, "init", "--bare", "-q")
    run_git(work, "init", "-q", "-b", "feat/fast")
    run_git(work, "config", "user.email", "a@b.c")
    run_git(work, "config", "user.name", "a")
    (work / "f.txt").write_text("hi\n", encoding="utf-8")
    run_git(work, "add", "f.txt")
    run_git(work, "commit", "-q", "-m", "init")
    run_git(work, "remote", "add", "origin", str(origin))
    run_git(work, "push", "-q", "origin", "feat/fast")

    monkeypatch.chdir(work)
    git_cmds: list[list[str]] = []
    real_run = outbound.subprocess.run

    def spy_run(argv, *args, **kwargs):
        git_cmds.append(list(argv))
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr(outbound.subprocess, "run", spy_run)
    assert outbound.pushed_branch() == "feat/fast"
    rev_parse_cmds = [cmd for cmd in git_cmds if cmd[:2] == ["git", "rev-parse"]]
    assert rev_parse_cmds == [["git", "rev-parse", "HEAD", "--abbrev-ref", "HEAD"]]

    # Detached HEAD raises ValueError.
    run_git(work, "checkout", "-q", "--detach", "HEAD")
    with pytest.raises(ValueError, match="HEAD is detached"):
        outbound.pushed_branch()

    # Outside git raises RuntimeError.
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.chdir(outside)
    with pytest.raises(RuntimeError):
        outbound.pushed_branch()

    # 2. ticket_texts parallelizes issue and comments fetches and preserves error semantics.
    loaded = settings(tmp_path, SHARED)
    barrier = threading.Barrier(2, timeout=2.0)

    def parallel_ticket(cfg, *args):
        barrier.wait()
        if args[-1].endswith("/comments?per_page=100"):
            return SimpleNamespace(returncode=0, stdout=json.dumps([[{"body": "c1"}, {"body": "c2"}]]), stderr="")
        return SimpleNamespace(returncode=0, stdout=json.dumps({"body": "goal"}), stderr="")

    monkeypatch.setattr(outbound, "call", parallel_ticket)
    assert outbound.ticket_texts(loaded, 42) == ["goal", "c1", "c2"]

    def pr_not_ticket(cfg, *args):
        if args[-1].endswith("/comments?per_page=100"):
            raise OSError("slot-1 comments failure")
        return SimpleNamespace(returncode=0, stdout=json.dumps({"body": "pr", "pull_request": {}}), stderr="")

    monkeypatch.setattr(outbound, "call", pr_not_ticket)
    with pytest.raises(ValueError, match="#42 is a PR, not a ticket"):
        outbound.ticket_texts(loaded, 42)

    def issue_exc_beats_comments_exc(cfg, *args):
        if args[-1].endswith("/comments?per_page=100"):
            raise RuntimeError("slot-1 failure")
        time.sleep(0.03)
        raise OSError("slot-0 issue failure")

    monkeypatch.setattr(outbound, "call", issue_exc_beats_comments_exc)
    with pytest.raises(OSError, match="slot-0 issue failure"):
        outbound.ticket_texts(loaded, 42)


@pytest.fixture
def orca_cli_identity(monkeypatch):
    from dkitchen import orca

    runtime_id = "runtime-1"
    bot = {"id": "fixture-bot", "name": "Test Bot", "paused": False, "self": True}
    home = {"id": "chat-root", "home": True, "homeOf": "owner", "closed": False, "self": True}
    results = {
        ("status",): {
            "target": {"kind": "local"}, "runtime": {"reachable": True, "runtimeId": runtime_id},
            "caller": {"orcaSessionId": "live-continuation", "live": True},
        },
        ("bot", "list"): {"bots": [bot], "unreachable": []},
        ("bot", "chats", "--bot", "fixture-bot"): {"bot": "Test Bot", "chats": [home]},
    }
    responses = {command: {"ok": True, "result": result, "_meta": {"runtimeId": runtime_id}}
                 for command, result in results.items()}
    calls = []
    run_local = subprocess.run

    def run(argv, **kwargs):
        if argv[0] == "git":
            return run_local(argv, **kwargs)
        assert argv[0] == "orca" and argv[-3:] == ["--environment", "local", "--json"]
        assert kwargs["timeout"] > 0 and kwargs["check"]
        assert kwargs["stderr"] == subprocess.DEVNULL
        command = tuple(argv[1:-3])
        calls.append(command)
        return SimpleNamespace(stdout=json.dumps(responses[command]))

    monkeypatch.setenv("ORCA_AGENT_SESSION_ID", "caller-context")
    monkeypatch.setattr(orca.subprocess, "run", run)
    return SimpleNamespace(bot=bot, home=home, results=results, responses=responses, calls=calls)


@pytest.mark.parametrize("agent", ["claude", "agy", "codex"])
def test_orca_identity_registers_an_owner_home_chat_using_the_bot_id(orca_cli_identity, agent):
    from dkitchen import orca

    orca_cli_identity.bot["agent"] = agent
    expected = orca.Binding(orca.local_host(), "fixture-bot", "chat-root")
    assert orca.verify("test bot") == expected
    assert orca_cli_identity.calls == list(orca_cli_identity.results)
    assert orca.current() == expected
    orca.verify_current(expected)


def test_orca_identity_availability_uses_local_host_and_survives_runtime_restart(orca_cli_identity, monkeypatch):
    from dkitchen import orca

    fixture = orca_cli_identity
    binding = orca.current()
    fixture.calls.clear()
    assert not orca.available(orca.Binding("another-host", binding.bot_id, binding.chat_id))
    assert not fixture.calls

    monkeypatch.delenv("ORCA_AGENT_SESSION_ID")
    fixture.results[("status",)].pop("caller")
    fixture.results[("status",)]["runtime"]["runtimeId"] = "runtime-2"
    for response in fixture.responses.values():
        response["_meta"]["runtimeId"] = "runtime-2"
    fixture.bot.pop("self")
    fixture.home["self"] = False
    assert orca.available(binding)

    fixture.home["id"] = "replacement-chat"
    assert not orca.available(binding)


@pytest.mark.parametrize(("changes", "error"), [
    ({"closed": True}, "unique open"),
    ({"home": False}, "unique open"),
    ({"homeOf": {"accountId": "teammate"}}, "unique open"),
    ({"homeOf": None}, "unique open"),
    ({"id": "bot-group-member-fixture"}, "unique open"),
    ({"self": False}, "selected Orca Bot"),
])
def test_orca_identity_refuses_an_unverifiable_owner_chat(orca_cli_identity, changes, error):
    from dkitchen import orca

    orca_cli_identity.home.update(changes)
    with pytest.raises(ValueError, match=error):
        orca.verify("Test Bot")


def test_orca_identity_refuses_ambiguous_names_and_home_chats(orca_cli_identity):
    from dkitchen import orca

    fixture = orca_cli_identity
    fixture.results[("bot", "list")]["bots"].append(
        {"name": "TEST BOT", "id": "other-bot", "paused": False}
    )
    with pytest.raises(ValueError, match="unique Orca Bot"):
        orca.verify("Test Bot")
    assert orca.verify("fixture-bot").bot_id == "fixture-bot"

    fixture.results[("bot", "chats", "--bot", "fixture-bot")]["chats"].append(
        {**fixture.home, "id": "second-home", "self": False}
    )
    with pytest.raises(ValueError, match="unique open"):
        orca.current()


@pytest.mark.parametrize("changes", [{"paused": True}, {"server": {"name": "another-server"}}])
def test_orca_identity_refuses_bots_that_are_paused_or_on_another_host(orca_cli_identity, changes):
    from dkitchen import orca

    orca_cli_identity.bot.update(changes)
    with pytest.raises(ValueError, match="active local"):
        orca.current()


def test_orca_identity_refuses_a_replaced_home_or_runtime(orca_cli_identity):
    from dkitchen import orca

    fixture = orca_cli_identity
    binding = orca.current()
    fixture.home["id"] = "replacement"
    with pytest.raises(ValueError, match="changed"):
        orca.verify_current(binding)

    fixture.responses[("bot", "list")]["_meta"]["runtimeId"] = "other-runtime"
    with pytest.raises(ValueError, match="runtime changed"):
        orca.current()


def test_orca_identity_refuses_native_claim_without_invoking_the_cli(orca_cli_identity, monkeypatch):
    from dkitchen import orca

    for name in ("ORCA_AGENT_SESSION_ID", "ORCA_STRUCTURED_SESSION"):
        monkeypatch.delenv(name, raising=False)
    assert not orca.in_orca()
    assert orca.in_orca({"ORCA_STRUCTURED_SESSION": "1"})
    with pytest.raises(ValueError, match="owner Home Chat"):
        orca.current()
    assert not orca_cli_identity.calls


@pytest.mark.parametrize("failure", ["timeout", "missing", "old", "invalid", "offline"])
def test_orca_identity_reports_only_safe_cli_errors(orca_cli_identity, monkeypatch, failure):
    from dkitchen import orca

    def run(argv, **kwargs):
        if failure == "timeout":
            raise subprocess.TimeoutExpired(argv, 5, output="private CLI output")
        if failure == "missing":
            raise OSError("private CLI output")
        if failure == "old":
            return SimpleNamespace(stdout='{"result":{"host":"private CLI output"}}')
        if failure == "invalid":
            return SimpleNamespace(stdout='{"private CLI output":')
        raise subprocess.CalledProcessError(1, argv, output="private CLI output")

    monkeypatch.setattr(orca.subprocess, "run", run)
    with pytest.raises(ValueError, match="Orca") as raised:
        orca.current()
    assert "private CLI output" not in str(raised.value)
    assert not orca.available(orca.Binding(orca.local_host(), "fixture-bot", "chat-root"))


@pytest.fixture
def orca_home_kitchen(orca_cli_identity, tmp_path, monkeypatch, capsys):
    from dkitchen import roles

    root = tmp_path.resolve() / "kitchen"
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / ".dkitchen.toml").write_text('repo = "org/kitchen"\n')
    nested = root / "nested"
    nested.mkdir()
    monkeypatch.chdir(nested)
    take = ["role", "take", "Designer", "--via", "orca-bot", "--bot", "fixture-bot"]
    assert ding.main(take) == 0
    capsys.readouterr()
    owner = roles.assignment("Designer", config.load())
    unrelated = tmp_path.resolve() / "unrelated"
    unrelated.mkdir()
    monkeypatch.chdir(unrelated)
    monkeypatch.setattr(watch, "gh", lambda *a: pytest.fail("unexpected GitHub request"))
    return SimpleNamespace(root=root, owner=owner, unrelated=unrelated, take=take)


def enqueue_home_mail(owner, key, text):
    from dkitchen import orca

    orca.enqueue({**owner.route, "sender": "peer", "client_message_id": key, "message": text})


@pytest.mark.parametrize("in_repo", [False, True])
def test_orca_home_watch_and_inbox_from_unrelated_directory(orca_home_kitchen, monkeypatch, capsys, in_repo):
    from dkitchen import orca, roles

    kitchen = orca_home_kitchen
    owner = kitchen.owner
    record = roles.holder(owner.role, owner.repo)
    assert record["kitchen_root"] == str(kitchen.root)
    if in_repo:
        subprocess.run(["git", "init", "-q", str(kitchen.unrelated)], check=True)
        (kitchen.unrelated / ".dkitchen.toml").write_text('repo = "other/project"\n')

    def poll(settings, repo, since, labels_since, seen, skip, role, versions):
        assert Path.cwd() == settings.root == kitchen.root
        assert (repo, role) == (owner.repo, owner.role)
        enqueue_home_mail(owner, "first", "Please review")
        return []

    monkeypatch.setattr(watch, "collect", poll)
    monkeypatch.setattr(watch, "pr_wakes", lambda *a: ([], {}))
    assert ding.main(["watch"]) == 0
    assert capsys.readouterr().out == "ORCA_INBOX_READY\n"
    assert Path.cwd() == kitchen.unrelated
    assert orca.delivery(owner.repo, "first")["state"] == "queued"
    assert ding.main(["inbox"]) == 0
    claim = json.loads(capsys.readouterr().out)
    batch = claim["batch_id"]
    assert [(item["id"], item["text"]) for item in claim["messages"]] == [("first", "Please review")]
    assert orca.delivery(owner.repo, "first")["state"] == "claimed"

    enqueue_home_mail(owner, "second", "Next request")
    assert ding.main(["inbox", "--resume", batch]) == 0
    assert json.loads(capsys.readouterr().out) == claim
    assert ding.main(["inbox", "--review", batch]) == 0
    assert json.loads(capsys.readouterr().out) == {"state": "needs_review", "batch_id": batch}
    assert ding.main(["inbox", "--review", batch]) == 1
    assert ding.main(["inbox", "--ack", batch]) == 1
    capsys.readouterr()
    assert ding.main(["inbox", "--ack", batch, "--receipt", "receipt-123"]) == 0
    assert json.loads(capsys.readouterr().out) == {"state": "acknowledged", "batch_id": batch}
    assert orca.delivery(owner.repo, "first")["state"] == "acknowledged"
    assert orca.delivery(owner.repo, "second")["state"] == "queued"


def test_orca_home_recovers_one_wake_alert_after_a_lost_ack(orca_cli_identity, tmp_path, monkeypatch, capsys):
    from uuid import uuid4

    from dkitchen import orca

    root = tmp_path / "kitchen"
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    cfg = settings(root, CHINESE)
    monkeypatch.chdir(root)
    assert ding.main(["role", "take", cfg.roles.orchestrator, "--via", "orca-bot", "--bot", "fixture-bot"]) == 0
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(watch, "collect", stop_at_remote_poll)
    run = str(uuid4())
    watch.record_wake_alert(cfg.repo, 42, run, 7, reason="runtime_changed")
    enqueue = orca.enqueue

    def crash(event):
        enqueue(event)
        raise OSError("lost inbox confirmation")

    with monkeypatch.context() as fault:
        fault.setattr(orca, "enqueue", crash)
        assert ding.main(["watch"]) == 1
    capsys.readouterr()
    assert ding.main(["watch"]) == 0
    notice = capsys.readouterr()
    assert notice.out == "ORCA_INBOX_READY\n" and run not in notice.err
    assert ding.main(["inbox"]) == 0
    batch = json.loads(capsys.readouterr().out)
    message, = batch["messages"]
    assert message["sender"] == "ding watch" and run in message["text"]
    assert "runtime changed" in message["text"] and "three" not in message["text"]
    assert ding.main(["inbox", "--ack", batch["batch_id"]]) == 0
    with pytest.raises(Stop):
        ding.main(["watch"])


def test_orca_home_same_holder_take_upgrades_a_legacy_record(orca_home_kitchen, monkeypatch, capsys):
    from dkitchen import roles

    kitchen = orca_home_kitchen
    owner = kitchen.owner
    record = roles.holder(owner.role, owner.repo)
    del record["kitchen_root"]
    ding.append_jsonl(roles.registry(owner.repo), record)
    enqueue_home_mail(owner, "legacy", "Queued before registration")
    assert ding.main(["inbox"]) == 1
    assert "ding role take" in capsys.readouterr().err

    monkeypatch.chdir(kitchen.root)
    assert ding.main(["watch", "--via", "orca-bot", "--for", "Designer",
                      "--until-ready", "--generation", str(owner.generation)]) == 0
    assert capsys.readouterr().out == "ORCA_INBOX_READY\n"
    assert ding.main(["inbox", "--role", "Designer", "--claim"]) == 0
    batch = json.loads(capsys.readouterr().out)["batch_id"]
    assert ding.main(["inbox", "--resume", batch]) == 0
    assert json.loads(capsys.readouterr().out)["batch_id"] == batch
    assert ding.main(kitchen.take) == 0
    capsys.readouterr()
    updated = roles.holder(owner.role, owner.repo)
    assert (updated["id"], updated["generation"]) == (record["id"], record["generation"])
    assert updated["kitchen_root"] == str(kitchen.root)

    monkeypatch.chdir(kitchen.unrelated)
    assert ding.main(["inbox", "--ack", batch]) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "acknowledged"
    assert ding.main(["inbox"]) == 0
    assert json.loads(capsys.readouterr().out) == {"batch_id": None, "messages": []}


@pytest.mark.parametrize("bad_record", [
    {"kitchen_root": "relative"},
    {"kitchen_root": None},
    {"generation": True},
    {"generation": "1"},
    {"id": "orca-bot:bad-id"},
    {"host": "wrong-host"},
    {"bot_id": "wrong-bot"},
    {"chat_id": "wrong-home"},
    {"repo": None},
])
def test_orca_home_refuses_bad_registrations(orca_home_kitchen, bad_record, capsys):
    from dkitchen import orca, roles

    owner = orca_home_kitchen.owner
    record = roles.holder(owner.role, owner.repo)
    if "repo" in bad_record:
        roles.registry(owner.repo).write_text("")
    ding.append_jsonl(roles.registry(owner.repo), {**record, **bad_record})
    enqueue_home_mail(owner, "pending", "Leave queued")
    for action in ("watch", "inbox"):
        assert ding.main([action]) == 1
        assert "kitchen checkout" in capsys.readouterr().err
    assert not watch.default_state(owner.repo, owner.role).exists()
    assert orca.delivery(owner.repo, "pending")["state"] == "queued"


@pytest.mark.parametrize("change", ["move", "symlink", "repo", "role"])
def test_orca_home_refuses_a_moved_or_reconfigured_checkout(orca_home_kitchen, change, capsys):
    from dkitchen import orca

    kitchen = orca_home_kitchen
    if change in {"move", "symlink"}:
        new = kitchen.root.with_name("moved")
        kitchen.root.rename(new)
        if change == "symlink":
            kitchen.root.symlink_to(new, target_is_directory=True)
    else:
        data = 'repo = "other/kitchen"\n' if change == "repo" else 'repo = "org/kitchen"\n[roles]\ndesigner = "Design"\n'
        (kitchen.root / ".dkitchen.toml").write_text(data)
    owner = kitchen.owner
    enqueue_home_mail(owner, "pending", "Leave queued")
    for action in ("watch", "inbox"):
        assert ding.main([action]) == 1
        assert "kitchen checkout" in capsys.readouterr().err
    assert not watch.default_state(owner.repo, owner.role).exists()
    assert orca.delivery(owner.repo, "pending")["state"] == "queued"


@pytest.mark.parametrize("action", ["watch", "inbox"])
@pytest.mark.parametrize("other_repo", ["org/kitchen", "other/kitchen"])
def test_orca_home_rechecks_uniqueness_before_wake_or_claim(orca_home_kitchen, monkeypatch, capsys, action, other_repo):
    from uuid import uuid4

    from dkitchen import orca, roles

    owner = orca_home_kitchen.owner
    record = roles.holder(owner.role, owner.repo)

    def add_assignment():
        other = {**record, "repo": other_repo, "role": "Verifier", "id": orca.PREFIX + str(uuid4())}
        roles.publish(other_repo, "Verifier", other, None, from_bot=False)
        enqueue_home_mail(owner, "pending", "Keep queued")

    if action == "watch":
        def poll(*args, **kwargs):
            add_assignment()
            return []

        monkeypatch.setattr(watch, "collect", poll)
        monkeypatch.setattr(watch, "pr_wakes", lambda *a: ([], {}))
    else:
        verify = orca.verify_current

        def verify_then_assign(binding):
            verify(binding)
            add_assignment()

        monkeypatch.setattr(orca, "verify_current", verify_then_assign)

    assert ding.main([action]) == 1
    captured = capsys.readouterr()
    assert "No unique standing role" in captured.err and captured.out == ""
    assert orca.delivery(owner.repo, "pending")["state"] == "queued"


def test_orca_home_refuses_multiple_current_roles(orca_home_kitchen, monkeypatch, capsys):
    from dkitchen import orca, roles

    kitchen = orca_home_kitchen
    owner = kitchen.owner
    monkeypatch.chdir(kitchen.root)
    assert ding.main(["role", "take", "Verifier", *kitchen.take[3:]]) == 0
    other = roles.assignment("Verifier", config.load())
    capsys.readouterr()
    enqueue_home_mail(owner, "designer", "Design request")
    enqueue_home_mail(other, "verifier", "Verify request")
    monkeypatch.chdir(kitchen.unrelated)
    for action in ("watch", "inbox"):
        assert ding.main([action]) == 1
        assert "No unique standing role" in capsys.readouterr().err
    assert orca.delivery(owner.repo, "designer")["state"] == "queued"
    assert orca.delivery(owner.repo, "verifier")["state"] == "queued"

    monkeypatch.chdir(kitchen.root)
    assert ding.main(["inbox", "--role", "Verifier", "--claim"]) == 0
    batch = json.loads(capsys.readouterr().out)["batch_id"]
    assert ding.main(["inbox", "--ack", batch]) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "acknowledged"


@pytest.mark.parametrize("action", ["watch", "inbox"])
def test_orca_home_command_is_fenced_by_role_handoff(orca_home_kitchen, monkeypatch, capsys, action):
    from dkitchen import orca, roles

    owner = orca_home_kitchen.owner
    record = roles.holder(owner.role, owner.repo)
    enqueue_home_mail(owner, "pending", "Leave queued")
    verify_current = orca.verify_current

    def handoff(binding):
        verify_current(binding)
        ding.append_jsonl(roles.registry(owner.repo), {**record, "generation": owner.generation + 2})

    monkeypatch.setattr(orca, "verify_current", handoff)
    assert ding.main([action]) == 1
    captured = capsys.readouterr()
    assert "changed hands" in captured.err and captured.out == ""
    assert Path.cwd() == orca_home_kitchen.unrelated
    assert not watch.default_state(owner.repo, owner.role).exists()
    assert orca.delivery(owner.repo, "pending")["state"] == "queued"


def test_orca_home_inbox_fences_batches_by_role_and_generation(orca_home_kitchen, capsys):
    from dkitchen import orca

    owner = orca_home_kitchen.owner
    for role, generation in (("Verifier", owner.generation), (owner.role, owner.generation - 1)):
        route = {"repo": owner.repo, "role": role, "generation": generation}
        key = f"{role}-{generation}"
        orca.enqueue({**route, "sender": "peer", "client_message_id": key, "message": "Different owner"})
        batch = orca.claim(**route)["batch_id"]
        before = orca.delivery(owner.repo, key)
        for option in ("--resume", "--review", "--ack"):
            assert ding.main(["inbox", option, batch]) == 1
            assert capsys.readouterr().out == ""
        assert orca.delivery(owner.repo, key) == before


def test_orca_side_chat_cannot_enter_home_inbox_or_native_inbox(orca_home_kitchen, orca_cli_identity,
                                                             monkeypatch, capsys):
    from dkitchen import inbox, orca

    owner = orca_home_kitchen.owner
    enqueue_home_mail(owner, "pending", "Home only")
    orca_cli_identity.home["self"] = False
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "native-session")
    monkeypatch.setattr(inbox, "wait", lambda *a, **kw: pytest.fail("Orca side chat reached native inbox"))
    for action in ("watch", "inbox"):
        assert ding.main([action]) == 1
        assert "owner Home Chat" in capsys.readouterr().err
    assert orca.delivery(owner.repo, "pending")["state"] == "queued"


@pytest.mark.parametrize("worker_terminal", [False, True])
def test_plain_inbox_retains_native_provider_behavior(monkeypatch, capsys, worker_terminal):
    from dkitchen import inbox

    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "native-session")
    if worker_terminal:
        monkeypatch.setenv("ORCA_TERMINAL_HANDLE", "terminal")
    inbox.deliver("native-session", "native message", None)
    assert ding.main(["inbox"]) == 0
    assert "native message" in capsys.readouterr().out


@pytest.fixture
def bot_watch(tmp_path, monkeypatch):
    from dkitchen import orca, roles

    cfg = config.Config(root=tmp_path, repo="example/kitchen")
    monkeypatch.setattr(config, "load", lambda: cfg)
    monkeypatch.setattr(orca, "verify", lambda bot: orca.Binding(orca.local_host(), bot, "home"))
    monkeypatch.setattr(orca, "available", lambda binding: True)
    monkeypatch.setattr(orca, "verify_current", lambda binding: None)
    monkeypatch.setattr(watch, "gh", lambda *a: pytest.fail("unexpected GitHub request"))
    monkeypatch.setattr(watch, "now", lambda: "2026-12-01T10:00:00Z")
    assert ding.main(["role", "take", "Designer", "--via", "orca-bot", "--bot", "test"]) == 0
    owner = roles.assignment("Designer", cfg)
    cmd = ["watch", "--via", "orca-bot", "--for", "Designer"]
    run = [*cmd, "--interval", "0.01", "--settle", "0", "--max-errors", "1", "--since", "2026-12-01T09:00:00Z"]
    return SimpleNamespace(cfg=cfg, owner=owner, path=watch.default_state(cfg.repo, "Designer"), run=run,
                           once=[*run, "--until-ready", "--generation", "1"], stop=[*cmd, "--stop"])


def test_orca_watch_until_ready_requires_a_generation_and_the_assigned_home(bot_watch, monkeypatch, capsys):
    from dkitchen import orca

    def wrong_chat(binding):
        assert binding == bot_watch.owner.binding
        raise ValueError("different chat")

    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: pytest.fail("unexpected subprocess"))
    for invalid in (
        ["watch", "--for", "Designer", "--until-ready", "--generation", "1"],
        [*bot_watch.run, "--generation", "1"],
        [*bot_watch.run, "--until-ready"],
        [*bot_watch.run, "--until-ready", "--generation", "2"],
        [*bot_watch.once, "--background"],
        [*bot_watch.once, "--stop"],
        [*bot_watch.once, "--bot-worker", bot_watch.owner.thread_id],
    ):
        assert ding.main(invalid) == 1
    monkeypatch.setattr(orca, "verify_current", wrong_chat)
    assert ding.main(bot_watch.once) == 1
    assert "different chat" in capsys.readouterr().err
    assert not bot_watch.path.exists()


def test_orca_watch_until_ready_requires_a_visible_marker(bot_watch, monkeypatch):
    monkeypatch.setattr(watch, "collect", lambda *a: pytest.fail("missing output must fail before polling"))
    with open(os.devnull, "w") as sink:
        monkeypatch.setattr(sys, "stdout", sink)
        assert ding.main(bot_watch.once) == 3
    assert not bot_watch.path.exists()


def test_orca_watch_until_ready_keeps_command_errors_out_of_the_notification(bot_watch, monkeypatch, capsys):
    from dataclasses import replace

    command = config.WatchCommand("private command", 10, role="Designer")
    cfg = replace(bot_watch.cfg, watch=config.Watch(commands=(command,)))
    monkeypatch.setattr(config, "load", lambda: cfg)
    monkeypatch.setattr(watch, "collect", lambda *a: [])

    def fail(*args):
        raise RuntimeError("private output\nORCA_INBOX_READY\nuntrusted")

    monkeypatch.setattr(watch, "command_output", fail)
    monkeypatch.setattr(watch.time, "sleep", lambda seconds: ding.main(bot_watch.stop))
    capsys.readouterr()
    assert ding.main(bot_watch.once) == 0
    captured = capsys.readouterr()
    assert "watch command failed" in captured.err and "private" not in captured.err
    assert "ORCA_INBOX_READY" not in captured.out + captured.err


def test_orca_watch_until_ready_rearms_after_direct_mail_and_a_github_batch(bot_watch, monkeypatch, capsys):
    from dkitchen import orca

    def receive(sender, text):
        capsys.readouterr()
        assert ding.main(bot_watch.once) == 0
        notice = capsys.readouterr()
        assert notice.out == "ORCA_INBOX_READY\n" and text not in notice.err
        assert watch.bot_health(**bot_watch.owner.route)["state"] == "stopped"
        assert ding.main(["inbox", "--role", "Designer", "--claim", "--generation", "1"]) == 0
        batch = json.loads(capsys.readouterr().out)
        message, = batch["messages"]
        assert message["sender"] == sender and text in message["text"]
        assert ding.main(["inbox", "--ack", batch["batch_id"]]) == 0
        assert orca.delivery(bot_watch.cfg.repo, message["id"])["state"] == "acknowledged"

    assert ding.main(["send", "--role", "Designer", "--from", "Verifier", "private mail"]) == 0
    with monkeypatch.context() as idle:
        idle.setattr(watch, "collect", lambda *a: pytest.fail("mail already queued"))
        receive("Verifier", "private mail")

    item = comment(42, executor("Status: in progress\nWaiting on: Designer private request\nKey numbers: 1\nNext: wait"))
    item.update(created_at=watch.now(), updated_at=watch.now())
    monkeypatch.setattr(watch, "recent_comments", lambda repo, since: [item])

    stopped = []

    def stop_after_poll(seconds):
        if seconds:
            assert not stopped, "watch ignored a stop request"
            stopped.append(seconds)
            assert ding.main(bot_watch.stop) == 0

    monkeypatch.setattr(watch.time, "sleep", stop_after_poll)
    receive("ding watch", "private request")
    capsys.readouterr()
    assert ding.main(bot_watch.once) == 0 and stopped
    assert "ORCA_INBOX_READY" not in capsys.readouterr().out
    assert not orca.has_mail(bot_watch.cfg.repo, "Designer")


@pytest.mark.parametrize("rate_limited", [False, True])
def test_orca_watch_until_ready_wakes_on_mail_during_sleep(bot_watch, monkeypatch, capsys, rate_limited):
    def collect(*args):
        if rate_limited:
            raise github.RateLimitError("core", time.time() + 1800)
        return []

    sent = []

    def send(seconds):
        assert not sent, "watch went back to sleep with pending mail"
        sent.append(seconds)
        assert ding.main(["send", "--role", "Designer", "--from", "Verifier", "urgent"]) == 0

    monkeypatch.setattr(watch, "collect", collect)
    monkeypatch.setattr(watch.time, "sleep", send)
    capsys.readouterr()
    assert ding.main([*bot_watch.once, "--interval", "60"]) == 0
    assert len(sent) == 1 and sent[0] <= watch.INBOX_POLL_SECONDS
    assert capsys.readouterr().out == "ORCA_INBOX_READY\n"


def test_orca_watch_until_ready_wakes_before_a_slow_poll_returns(bot_watch, monkeypatch, capsys):
    release = threading.Event()
    workers = []

    def collect(*args):
        workers.append(threading.current_thread())
        assert ding.main(["send", "--role", "Designer", "--from", "Verifier", "urgent"]) == 0
        assert release.wait(3), "mail did not interrupt the poll"
        return []

    monkeypatch.setattr(watch, "INBOX_POLL_SECONDS", 0.02)
    monkeypatch.setattr(watch, "collect", collect)
    capsys.readouterr()
    try:
        assert ding.main(bot_watch.once) == 0
        assert capsys.readouterr().out == "ORCA_INBOX_READY\n"
        assert json.loads(bot_watch.path.read_text())["since"] == bot_watch.run[-1]
    finally:
        release.set()
        for worker in workers:
            worker.join(timeout=3)


@pytest.mark.parametrize("mode", ["run", "once"])
@pytest.mark.parametrize("crash", ["before", "after", "enqueued"])
def test_orca_watch_recovers_the_cursor_and_one_copy_of_the_batch(bot_watch, monkeypatch, capsys, crash, mode):
    from dkitchen import orca, roles

    box = bot_watch
    replace, enqueue = Path.replace, orca.enqueue
    proposed = []

    def collect(config, repo, since, labels_since, seen, *args, **kwargs):
        if "still waiting" in seen:
            assert ding.main(box.stop) == 0
            return []
        return [(watch.now(), "still waiting", True)]

    def replace_cursor(src, dst):
        if dst == box.path and (pending := json.loads(src.read_text()).get("bot_pending")):
            proposed.append(pending["id"])
            if crash == "before":
                raise OSError("before cursor commit")
            if crash == "after":
                replace(src, dst)
                raise OSError("after cursor commit")
        return replace(src, dst)

    def enqueue_and_fail(event):
        enqueue(event)
        raise OSError("after inbox commit")

    monkeypatch.setattr(watch, "collect", collect)
    with monkeypatch.context() as fault:
        fault.setattr(Path, "replace", replace_cursor)
        fault.setattr(orca, "enqueue", enqueue_and_fail)
        assert ding.main(getattr(box, mode)) == 1
    assert "ORCA_INBOX_READY" not in capsys.readouterr().out
    state = json.loads(box.path.read_text())
    assert ("bot_pending" in state) == (crash != "before")
    assert state["since"] == (box.run[-1] if crash == "before" else watch.now())
    assert ding.main(getattr(box, mode)) == 0
    assert ("ORCA_INBOX_READY" in capsys.readouterr().out) == (mode == "once")
    state = json.loads(box.path.read_text())
    assert "bot_pending" not in state and state["seen"] == {"still waiting": watch.now()}
    assert state["since"] == state["labels_since"] == watch.now()
    claim = roles.bot_inbox(box.cfg, "Designer", None, None)
    message, = claim["messages"]
    assert message["sender"] == "ding watch" and message["text"] == "still waiting"
    if crash != "before":
        assert proposed == [message["id"]]
    assert not roles.bot_inbox(box.cfg, "Designer", None, None)["messages"]


def test_orca_watch_stays_up_for_same_second_events_and_stops_cleanly(bot_watch, monkeypatch):
    from dkitchen import orca, roles

    observed = []

    def collect(config, repo, since, labels_since, seen, *args, **kwargs):
        observed.append(set(seen))
        if len(observed) > 6:
            raise RuntimeError("watch did not advance")
        if len(seen) == 2:
            assert ding.main(bot_watch.stop) == 0
            return []
        return [(watch.now(), ["first", "second"][len(seen)], True)]

    monkeypatch.setattr(watch, "collect", collect)
    assert ding.main(bot_watch.run) == 0
    assert observed == [set(), set(), {"first"}, {"first"}, {"first", "second"}]
    assert watch.bot_health(**bot_watch.owner.route)["state"] == "stopped"
    assert ding.main(["send", "--role", "Designer", "--from", "Verifier", "peer"]) == 0
    batch = roles.bot_inbox(bot_watch.cfg, "Designer", None, None, generation=1)
    assert [row["text"] for row in batch["messages"]] == ["first", "second", "[from Verifier]\npeer"]
    assert len({row["id"] for row in batch["messages"]}) == 3
    assert not orca.has_mail("example/kitchen", "Designer")


@pytest.mark.parametrize("mode", ["run", "once"])
def test_orca_watch_losing_the_role_mid_poll_cannot_advance_or_deliver(bot_watch, monkeypatch, capsys, mode):
    from dkitchen import orca

    def takeover(*args, **kwargs):
        assert ding.main(["role", "take", "Designer", "--via", "orca-bot", "--bot", "new"]) == 0
        return [(watch.now(), "obsolete", True)]

    monkeypatch.setattr(watch, "collect", takeover)
    assert ding.main(getattr(bot_watch, mode)) == 0
    assert "ORCA_INBOX_READY" not in capsys.readouterr().out
    assert json.loads(bot_watch.path.read_text())["since"] == bot_watch.run[-1]
    assert not orca.has_mail("example/kitchen", "Designer")
    assert ding.main(["ready", "--role", "Designer", "--generation", "1"]) == 2
    assert ding.main(["inbox", "--role", "Designer", "--claim", "--generation", "1"]) == 1


def test_orca_watch_recovers_committed_mail_before_native_handoff(bot_watch, monkeypatch, capsys):
    from dkitchen import orca

    def unavailable(event):
        raise OSError("unavailable")

    monkeypatch.setattr(watch, "collect", lambda *args, **kw: [(watch.now(), "unpublished", True)])
    with monkeypatch.context() as patch:
        patch.setattr(orca, "enqueue", unavailable)
        assert ding.main(bot_watch.run) == 1
    pending = json.loads(bot_watch.path.read_text())["bot_pending"]
    monkeypatch.setenv("CLAUDE_CODE_HOST_SESSION_ID", "native")
    capsys.readouterr()
    assert ding.main(["role", "take", "Designer"]) == 0
    output = capsys.readouterr().out
    assert output.count("unpublished") == 1 and pending["id"] in output
    assert "bot_pending" not in json.loads(bot_watch.path.read_text())
    assert orca.delivery(bot_watch.cfg.repo, pending["id"])["state"] == "handed_over"


def test_orca_ready_is_local_and_distinguishes_unhealthy_idle_and_pending(bot_watch, monkeypatch):
    from dkitchen import orca

    check = ["ready", "--role", "Designer"]
    owner = bot_watch.owner
    worker = watch.BotWatch(owner)
    monkeypatch.setattr(orca, "available", lambda *a: pytest.fail("no CLI when idle"))
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("unexpected subprocess"))
    assert ding.main(check) == 2
    with ding.writer(worker.path.with_suffix(".lock")):
        worker.update("running")
        assert ding.main(check) == 1
        assert ding.main(bot_watch.run) == 1
        worker.status["heartbeat_ns"] = 1
        watch._replace(worker.path, worker.status)
        assert watch.bot_health(**owner.route)["state"] == "stale"
        assert ding.main(check) == 2
        worker.update("error", "poll failed")
        assert ding.main(check) == 2
        worker.update("running")
    assert ding.main(check) == 2
    orca.enqueue({**owner.route, "sender": "peer", "client_message_id": "fixture", "message": "test"})
    monkeypatch.setattr(orca, "available", lambda *a: False)
    assert ding.main(check) == 2
    monkeypatch.setattr(orca, "available", lambda *a: True)
    assert [ding.main(check) for _ in range(2)] == [0, 0]
    assert orca.outstanding(**owner.route)["pending"] == 1
    monkeypatch.setattr(config, "load", lambda: config.Config(root=bot_watch.cfg.root))
    assert ding.main(check) == 2


@pytest.mark.parametrize("mode", ["run", "once"])
def test_orca_watch_poll_failure_keeps_last_error_but_no_private_output(bot_watch, monkeypatch, capsys, mode):
    def failed(*a, **kw):
        raise RuntimeError("private response")

    monkeypatch.setattr(watch, "collect", failed)
    assert ding.main(getattr(bot_watch, mode)) == 2
    output = capsys.readouterr()
    assert "ORCA_INBOX_READY" not in output.out
    if mode == "once":
        assert "private response" not in output.out + output.err
    health = watch.bot_health(**bot_watch.owner.route)
    assert health["state"] == "stopped"
    assert "RuntimeError" in health["last_error"] and "private response" not in str(health)
    assert ding.main(["ready", "--role", "Designer"]) == 2


def test_orca_watch_uses_stable_keys_for_edits_during_the_cursor_second(bot_watch, monkeypatch):
    item = comment(42, executor("Status: in progress\nWaiting on: Designer\nKey numbers: 1\nNext: review"))
    item.update(created_at="2026-12-01T09:55:00Z", updated_at=watch.now())
    other = {**item, "html_url": "different-comment"}
    monkeypatch.setattr(watch, "recent_comments", lambda repo, since: [item])
    args = (bot_watch.cfg, bot_watch.cfg.repo)
    event, = watch.collect(*args, bot_watch.run[-1], "", set(), set(), role="Designer")
    monkeypatch.setattr(watch, "recent_comments", lambda repo, since: [item, other])
    new, = watch.collect(*args, watch.now(), "", {event[1]}, set(), role="Designer")
    assert new[1].endswith("different-comment")


def test_orca_ready_reports_invalid_health_as_an_error(bot_watch):
    health = watch._health_path(bot_watch.owner.repo, bot_watch.owner.role)
    health.parent.mkdir(parents=True)
    health.write_text("{}")
    assert ding.main(["ready", "--role", "Designer"]) == 2


def test_orca_watch_separates_default_cursors_with_colliding_repository_names(tmp_path):
    first, second = "one/two-three", "one-two/three"
    path = watch.default_state(first, "Designer")
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"watch_repo": first, "since": "2026-12-01T00:00:00Z"}))
    assert watch.default_state(first, "Designer") == path
    assert watch.default_state(second, "Designer") != path


def test_orca_background_watch_starts_stops_and_restarts(orca_cli_identity, tmp_path, monkeypatch):
    from dkitchen import roles

    monkeypatch.chdir(tmp_path)
    (tmp_path / ".dkitchen.toml").write_text('repo = "example/kitchen"\n')
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("PYTHONPATH", str(Path(ding.__file__).parents[1]))
    gh = tmp_path / "gh"
    gh.write_text("#!/bin/sh\nprintf 'HTTP/2 200 OK\\n\\n[]\\n'\n")
    gh.chmod(0o700)
    cfg = config.Config(root=tmp_path, repo="example/kitchen")
    monkeypatch.setattr(config, "load", lambda: cfg)
    assert ding.main(["role", "take", "Designer", "--via", "orca-bot", "--bot", "fixture-bot"]) == 0
    owner = roles.assignment("Designer", cfg)
    cmd = ["watch", "--via", "orca-bot", "--for", "Designer", "--interval", "0.1", "--settle", "0"]
    children = []
    original = subprocess.Popen

    def start(*args, **kwargs):
        child = original(*args, **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(subprocess, "Popen", start)
    for attempt in range(2):
        try:
            assert ding.main([*cmd, "--background"]) == 0
            assert watch.bot_health(**owner.route)["pid"] == children[attempt].pid
            assert ding.main(["ready", "--role", "Designer"]) == 1
            assert ding.main(cmd) == 1
            assert ding.main([*cmd, "--stop"]) == 0
            assert children[attempt].wait(timeout=10) == 0
            assert ding.main(["ready", "--role", "Designer"]) == 2
        finally:
            for worker in children:
                if worker.poll() is None:
                    worker.terminate()
                    worker.wait(timeout=10)


def test_orca_watch_recognizes_old_comment_lines_and_distinguishes_full_revisions(bot_watch, monkeypatch):
    item = comment(42, executor("Status: in progress\nWaiting on: Designer\nKey numbers: 1\nNext: review"))
    item.update(created_at="2026-12-01T09:55:00Z", updated_at=watch.now())
    monkeypatch.setattr(watch, "recent_comments", lambda repo, since: [item])
    versions = {}
    args = (bot_watch.cfg, bot_watch.cfg.repo, watch.now(), "")

    def poll(seen):
        return watch.collect(*args, seen, set(), "Designer", versions)

    stamp, line, _ = poll({})[0]
    legacy = line.replace(" edited a comment", " comment")
    assert legacy != line and not poll({legacy: stamp})
    seen = {versions[line]: stamp}
    assert not poll(seen)
    item["body"] = item["body"].replace("numbers: 1", "numbers: 2")
    assert poll(seen) == [(stamp, line, True)]
    seen[versions[line]] = stamp
    assert not poll(seen)
    item["updated_at"] = "2026-12-01T10:01:00Z"
    assert poll(seen) and poll({line: stamp})


def test_orca_watch_preserves_initial_label_window_from_native_cursor_on_failure(bot_watch, monkeypatch):
    path = bot_watch.path
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"since": bot_watch.run[-1], "seen": []}))
    bounds = []

    def fail(config, repo, since, labels_since, *args):
        bounds.append(labels_since)
        raise RuntimeError("offline")

    monkeypatch.setattr(watch, "collect", fail)
    assert ding.main(bot_watch.run) == 2
    initial = watch.now()
    monkeypatch.setattr(watch, "now", lambda: "2026-12-01T10:05:00Z")
    assert ding.main(bot_watch.run) == 2
    assert bounds == [initial, initial]


def test_orca_watch_command_alone_commits_before_the_next_github_read(bot_watch, monkeypatch):
    from dataclasses import replace
    from dkitchen import roles

    command = config.WatchCommand("check", 10, role="Designer")
    cfg = replace(bot_watch.cfg, watch=config.Watch(commands=(command,)))
    monkeypatch.setattr(config, "load", lambda: cfg)
    monkeypatch.setattr(watch, "command_output", lambda *a: "transient")
    polls = []

    def collect(*args):
        polls.append(1)
        if len(polls) == 1:
            return []
        raise RuntimeError("offline")

    monkeypatch.setattr(watch, "collect", collect)
    assert ding.main(bot_watch.run) == 2
    state = json.loads(bot_watch.path.read_text())
    assert state["since"] == bot_watch.run[-1]
    assert state["command_output"] == {"check": "transient"}
    claim = roles.bot_inbox(cfg, "Designer", None, None)
    assert [message["text"] for message in claim["messages"]] == ["transient"]


def test_watch_command_never_waits_for_a_reference_only_comment(command_watch, monkeypatch, capsys):
    monkeypatch.setattr(watch, "collect", lambda *a: [(watch.now(), "reference", False)])
    assert command_watch(config.WatchCommand("printf ready", 10), extra=["--settle", "300"]) == 0
    assert "ready" in capsys.readouterr().out


def test_watch_keeps_the_first_default_cursor_when_native_hands_off_mid_poll(tmp_path, monkeypatch):
    from dkitchen import roles

    cfg = config.Config(root=tmp_path, repo="o/r")
    monkeypatch.setattr(config, "load", lambda: cfg)
    monkeypatch.setattr(watch.inbox, "current_session", lambda: ("codex", FIRST))
    record = {"kind": "codex", "id": FIRST, "generation": 1}
    monkeypatch.setattr(roles, "holder", lambda *a: record)
    monkeypatch.setattr(watch, "pr_wakes", lambda *a: ([], {}))

    def transfer(*args):
        record.update(kind="orca-bot", id="new", generation=2)
        return [(watch.now(), "pending", True)]

    monkeypatch.setattr(watch, "collect", transfer)
    since = "2026-12-01T09:00:00Z"
    assert ding.main(["watch", "--for", "Designer", "--since", since, "--settle", "0"]) == 3
    state = json.loads(watch.default_state(cfg.repo, "Designer").read_text())
    assert state["since"] == since and state["seen"] == [] and state["watch_repo"] == cfg.repo


def test_watch_reuses_width_variant_cursor_across_native_and_bot_handoffs(tmp_path):
    name, legacy = "总设计（训练）", "总设计(训练)"
    cfg = config.Config(root=tmp_path, repo="o/r", roles=config.Roles(designer=name))
    path = watch.default_state(cfg.repo, legacy)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"since": watch.now(), "seen": []}))
    for spelling in (legacy, name):
        args = SimpleNamespace(role=spelling, state=None)
        assert watch.target(args, cfg, cfg.repo) == (name, path)
    watch.default_state(cfg.repo, name).write_text(path.read_text())
    with pytest.raises(ValueError, match="Multiple legacy"):
        watch.role_state(cfg, cfg.repo, name)


def test_orca_watch_recovers_an_alias_after_a_different_kitchen_takes_the_default_path(tmp_path):
    from dkitchen import orca

    repo, other = "one/two-three", "one-two/three"
    cfg = config.Config(root=tmp_path, repo=repo, roles=config.Roles(aliases={"Designer": ("Design",)}))
    old = watch.default_state(repo, "Design")
    old.parent.mkdir(parents=True)
    pending = {"repo": repo, "role": "Designer", "generation": 1, "id": "wake", "text": "decision needed",
               "sender": "ding watch"}
    old.write_text(json.dumps({"since": watch.now(), "seen": [], "watch_repo": repo, "bot_pending": pending}))
    foreign = watch.default_state(other, "Designer")
    foreign.write_text(json.dumps({"watch_repo": other}))
    scoped = watch.default_state(repo, "Designer")
    assert scoped.parent != old.parent
    assert watch.role_state(cfg, repo, "Designer") == old
    watch.recover_bot_mail(cfg, repo, "Designer", 1)
    assert [m["id"] for m in orca.claim(repo, "Designer", 1)["messages"]] == ["wake"]
    assert "bot_pending" not in json.loads(old.read_text())
    assert json.loads(foreign.read_text()) == {"watch_repo": other}
    scoped.parent.mkdir(parents=True)
    scoped.write_text(json.dumps({"watch_repo": repo}))
    with pytest.raises(ValueError, match="Multiple legacy"):
        watch.role_state(cfg, repo, "Designer")
