"""Claude Code sessions as executors: file inbox, claim, owner lines, dispatch, and task-exit wakes."""

import fcntl
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from dkitchen import ding, inbox

THREAD_ID = "00000000-0000-4000-8000-000000000001"
CLAUDE_ID = "local_11111111-2222-4333-8444-555555555555"
TRANSCRIPT_ID = "99999999-8888-4777-8666-555555555555"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(ding, "app_server", lambda *a, **k: pytest.fail("must not connect to App Server"))


class Waiter:
    """Hold a session's listener lock the way `ding inbox --wait` does."""

    def __init__(self, session_id):
        _, lock, info = inbox.paths(session_id)
        lock.parent.mkdir(parents=True, exist_ok=True)
        self.handle = open(lock, "a+")  # noqa: SIM115 - held until close(), like a running waiter
        fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX)
        info.write_text(json.dumps({"pid": os.getpid(), "transcript_id": TRANSCRIPT_ID, "cwd": "/w"}))

    def close(self):
        self.handle.close()


@pytest.fixture
def waiter():
    held = []
    yield lambda session_id=CLAUDE_ID: held.append(Waiter(session_id)) or held[-1]
    for item in held:
        item.close()


def test_identity_prefers_codex_then_desktop_then_transcript():
    assert inbox.current_session({"CODEX_THREAD_ID": THREAD_ID, "CLAUDE_CODE_SESSION_ID": TRANSCRIPT_ID}) == (
        "codex", THREAD_ID)
    assert inbox.current_session({"CLAUDE_CODE_HOST_SESSION_ID": CLAUDE_ID,
                                  "CLAUDE_CODE_SESSION_ID": TRANSCRIPT_ID}) == ("claude", CLAUDE_ID)
    assert inbox.current_session({"CLAUDE_CODE_SESSION_ID": TRANSCRIPT_ID}) == ("claude", TRANSCRIPT_ID)
    assert inbox.current_session({"CODEX_THREAD_ID": "invalid", "CLAUDE_CODE_SESSION_ID": "bad id"}) is None
    assert inbox.current_session({}) is None


def test_deliver_reports_no_listener_and_keeps_the_message():
    result = inbox.deliver(CLAUDE_ID, "hello", "Orchestrator")
    assert result["outcome"] == "no_listener"
    assert [event["text"] for event in inbox.unread(inbox.paths(CLAUDE_ID)[0])] == ["hello"]


def test_deliver_with_live_waiter_is_queued(waiter):
    waiter()
    result = inbox.deliver(CLAUDE_ID, "hello", "Orchestrator")
    assert result["outcome"] == "inbox_queued" and result["listener_pid"] == os.getpid()


def test_take_marks_read_and_supersede_withdraws_only_that_senders_unread():
    inbox.deliver(CLAUDE_ID, "old relay", "Orchestrator")
    inbox.deliver(CLAUDE_ID, "designer note", "Designer")
    result = inbox.deliver(CLAUDE_ID, "new relay", "Orchestrator", supersede=True)
    assert len(result["withdrawn"]) == 1
    assert [event["text"] for event in inbox.take(CLAUDE_ID)] == ["designer note", "new relay"]
    assert inbox.take(CLAUDE_ID) == []
    assert inbox.last_read(CLAUDE_ID) is not None


def test_one_waiter_per_session(waiter, capsys):
    waiter()
    assert inbox.wait(CLAUDE_ID, block=True, poll=0.01) == 1
    assert "already runs" in capsys.readouterr().err


def test_wait_blocks_until_a_message_arrives_and_records_itself(capsys):
    results = []
    worker = threading.Thread(target=lambda: results.append(
        inbox.wait(CLAUDE_ID, block=True, poll=0.02, environ={"CLAUDE_CODE_SESSION_ID": TRANSCRIPT_ID})))
    worker.start()
    deadline = time.monotonic() + 5
    while inbox.listener(CLAUDE_ID) is None and time.monotonic() < deadline:
        time.sleep(0.01)
    recorded = inbox.listener(CLAUDE_ID)
    assert recorded["transcript_id"] == TRANSCRIPT_ID and recorded["pid"] == os.getpid()
    assert inbox.deliver(CLAUDE_ID, "wake up", "Orchestrator")["outcome"] == "inbox_queued"
    worker.join(5)
    assert results == [0]
    out = capsys.readouterr().out
    assert "wake up" in out and "from Orchestrator" in out
    assert inbox.listener(CLAUDE_ID) is None


def test_send_to_claude_target(waiter, capsys):
    assert ding.main(["send", CLAUDE_ID, "--from", "Orchestrator", "--message", "first"]) == ding.NO_LISTENER_EXIT == 3
    assert "no_listener" in capsys.readouterr().err
    assert ding.main(["send", CLAUDE_ID, "--from", "Orchestrator", "--message", "allowed",
                      "--allow-no-listener"]) == 0
    err = capsys.readouterr().err
    assert "inbox_queued" in err and "no live listener" in err
    waiter()
    assert ding.main(["send", f"claude:{CLAUDE_ID}", "--from", "Orchestrator", "--message", "second",
                      "--steer", "--supersede"]) == 0
    err = capsys.readouterr().err
    assert "inbox_queued" in err and "withdrew 2" in err
    assert [event["text"] for event in inbox.take(CLAUDE_ID)] == ["[from Orchestrator]\nsecond"]
    assert ding.main(["send", CLAUDE_ID, "--message", "x", "--interrupt"]) == 1
    assert "--interrupt" in capsys.readouterr().err
    sent = [json.loads(line) for line in (ding.run_registry().parent / "sent.jsonl").read_text().splitlines()]
    assert [event["outcome"] for event in sent if event["event"] == "send_result"] == [
        "no_listener", "no_listener", "inbox_queued"]


def test_send_allow_no_listener_still_fails_on_write_error(monkeypatch, capsys):
    monkeypatch.setattr(inbox, "deliver", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    assert ding.main(["send", CLAUDE_ID, "--message", "x", "--allow-no-listener"]) == 1
    err = capsys.readouterr().err
    assert "failed" in err and "disk full" in err


def test_send_allow_no_listener_with_role(tmp_path, monkeypatch, capsys):
    from dkitchen import config
    monkeypatch.setattr(config, "load", lambda *args: config.Config(root=tmp_path, repo="example/project"))
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", AGY_ID)
    assert ding.main(["role", "take", "Designer"]) == 0
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID")
    capsys.readouterr()

    assert ding.main(["send", "--role", "Designer", "--message", "default"]) == ding.NO_LISTENER_EXIT
    assert [event["text"] for event in inbox.take(AGY_ID)] == ["default"]
    assert ding.main(["send", "--role", "Designer", "--allow-no-listener", "--message", "allowed"]) == 0
    assert "inbox_queued" in capsys.readouterr().err
    assert [event["text"] for event in inbox.take(AGY_ID)] == ["allowed"]


def test_bare_uuid_is_claude_only_after_a_waiter_ran(waiter):
    assert ding.resolve_target(TRANSCRIPT_ID, None, None) == TRANSCRIPT_ID
    waiter(TRANSCRIPT_ID)
    assert ding.resolve_target(TRANSCRIPT_ID, None, None) == f"claude:{TRANSCRIPT_ID}"


def test_owner_lines_of_both_kinds(monkeypatch):
    comments = [{"body": f"Codex owner: {THREAD_ID}"}, {"body": f"Status: in progress\n\nClaude owner: `{CLAUDE_ID}`"}]

    def gh(arguments):
        if arguments[0] == "repo":
            return {"nameWithOwner": "example/project"}
        if "--paginate" not in arguments:
            return {"body": "ticket"}
        return [comments]

    monkeypatch.setattr(ding, "gh_json", gh)
    assert ding.issue_session(42, repo="example/project") == f"claude:{CLAUDE_ID}"
    assert ding.ticket_owners("example/project", 42) == [THREAD_ID, f"claude:{CLAUDE_ID}"]
    comments.append({"body": f"Codex owner: {THREAD_ID}"})
    assert ding.issue_session(42, repo="example/project") == THREAD_ID


def test_live_owners_count_a_claude_owner_only_with_a_waiter(monkeypatch, waiter):
    monkeypatch.setattr(ding, "ticket_owners", lambda repo, number: [f"claude:{CLAUDE_ID}"])
    assert ding.live_ticket_owners("example/project", 42, None) == []
    waiter()
    assert [owner["id"] for owner in ding.live_ticket_owners("example/project", 42, None)] == [f"claude:{CLAUDE_ID}"]


@pytest.fixture
def gh_comments(monkeypatch):
    posted = []
    run = subprocess.run

    def fake_run(argv, *args, **kwargs):
        if argv[:3] == ["gh", "issue", "comment"]:
            posted.append({"argv": argv, "body": kwargs.get("input")})
            return subprocess.CompletedProcess(argv, 0, "https://github.com/example/project/issues/42#issuecomment-1\n", "")
        return run(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fake_run)
    return posted


@pytest.mark.parametrize("environment,label,session_id,next_step", [
    ({"CODEX_THREAD_ID": THREAD_ID}, "Codex", THREAD_ID, "nothing"),
    ({"CLAUDE_CODE_HOST_SESSION_ID": CLAUDE_ID}, "Claude", CLAUDE_ID, "ding inbox --wait"),
])
def test_claim_posts_owner_line_with_status_block(monkeypatch, gh_comments, capsys,
                                                  environment, label, session_id, next_step):
    for key, value in environment.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(ding, "live_ticket_owners", lambda *a: [])
    assert ding.main(["claim", "example/project#42"]) == 0
    body = gh_comments[0]["body"]
    assert body.startswith("Status: in progress\nWaiting on: none\n")
    assert f"{label} owner: {session_id}" in body and f"{label} session: {session_id}" in body
    assert gh_comments[0]["argv"][3:6] == ["42", "--repo", "example/project"]
    assert next_step in capsys.readouterr().out


def test_claim_refuses_another_working_owner_unless_replace(monkeypatch, gh_comments, capsys):
    monkeypatch.setenv("CLAUDE_CODE_HOST_SESSION_ID", CLAUDE_ID)
    monkeypatch.setattr(ding, "live_ticket_owners", lambda *a: [{"id": THREAD_ID, "name": "Run"}])
    assert ding.main(["claim", "example/project#42"]) == 1
    assert "still working" in capsys.readouterr().err and gh_comments == []
    assert ding.main(["claim", "example/project#42", "--replace"]) == 0
    monkeypatch.setattr(ding, "live_ticket_owners", lambda *a: [{"id": f"claude:{CLAUDE_ID}", "name": "me"}])
    assert ding.main(["claim", "example/project#42"]) == 0


def test_claim_accepts_bare_integer_ticket(monkeypatch, gh_comments, capsys):
    monkeypatch.setenv("CODEX_THREAD_ID", THREAD_ID)
    monkeypatch.setattr(ding, "github_repository", lambda: "example/project")
    monkeypatch.setattr(ding, "live_ticket_owners", lambda *a: [])
    assert ding.main(["claim", "2396"]) == 0
    assert gh_comments[0]["argv"][3:6] == ["2396", "--repo", "example/project"]
    assert f"Codex owner: {THREAD_ID}" in gh_comments[0]["body"]
    assert ding.main(["claim", "0"]) == 1
    assert "claim takes a ticket" in capsys.readouterr().err


def test_claim_outside_a_session_refuses(capsys):
    assert ding.main(["claim", "example/project#42"]) == 1
    assert "inside the executor's own session" in capsys.readouterr().err


@pytest.fixture
def kitchen(tmp_path, monkeypatch):
    def write(default=None):
        text = 'repo = "example/project"\n'
        if default:
            text += f'[executor]\ndefault = "{default}"\n'
        (tmp_path / ".dkitchen.toml").write_text(text)
    monkeypatch.setattr(ding, "live_ticket_owners", lambda *a: [])
    return write


def test_new_with_claude_default_prints_the_message_and_opens_nothing(kitchen, capsys, tmp_path):
    kitchen("claude")
    brief = tmp_path / "brief.md"
    brief.write_text("Do the work.")
    assert ding.main(["new", "--issue", "42", "--message-file", str(brief)]) == 0
    captured = capsys.readouterr()
    assert captured.out == ("You own ticket example/project#42. Before anything else, run "
                            "`ding claim example/project#42` and do what it prints.\n\nDo the work.\n")
    assert "Claude Code session" in captured.err


def test_new_print_overrides_and_executor_flag(kitchen, capsys, tmp_path):
    kitchen()
    assert ding.main(["new", "--issue", "42", "--message", "Go", "--print", "--cwd", str(tmp_path)]) == 0
    assert f"Work in {tmp_path}." in capsys.readouterr().out
    assert ding.main(["new", "--issue", "42", "--message", "Go", "--executor", "claude"]) == 0
    assert "Claude Code session" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        ding.main(["new", "--issue", "42", "--message", "Go"])
    assert "--cwd is required" in capsys.readouterr().err


def test_new_refuses_a_working_owner_before_printing(kitchen, monkeypatch, capsys):
    kitchen("claude")
    monkeypatch.setattr(ding, "live_ticket_owners", lambda *a: [{"id": f"claude:{CLAUDE_ID}", "name": "x"}])
    assert ding.main(["new", "--issue", "42", "--message", "Go"]) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and "still working" in captured.err


def test_executor_default_is_validated(tmp_path):
    from dkitchen import config
    (tmp_path / ".dkitchen.toml").write_text('[executor]\ndefault = "gemini"\n')
    with pytest.raises(ValueError, match="executor"):
        config.load(tmp_path)


def test_task_exit_wakes_a_claude_session_through_its_inbox(waiter, tmp_path):
    waiter()
    args = SimpleNamespace(record=str(tmp_path / "exit.jsonl"), thread_id=f"claude:{CLAUDE_ID}",
                           message="Task job exited", socket=None, progress=None)
    assert ding.run_task(args, ["true"]) == 0
    records = [json.loads(line) for line in (tmp_path / "exit.jsonl").read_text().splitlines()]
    assert records[-1]["event"] == "notification" and records[-1]["outcome"] == "inbox_queued"
    assert [event["text"] for event in inbox.take(CLAUDE_ID)] == ["Task job exited"]


def test_launch_from_claude_session_records_it_as_the_wake_target(monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_CODE_HOST_SESSION_ID", CLAUDE_ID)
    started = []
    real_run = subprocess.run

    def fake_run(argv, *args, **kwargs):
        if argv and str(argv[0]).endswith("tmux"):
            started.append(argv)
            return subprocess.CompletedProcess(argv, 0, "ding-job\tjob\n", "")
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr(ding.shutil, "which", lambda name: "/usr/bin/tmux")
    monkeypatch.setattr(subprocess, "run", fake_run)
    assert ding.main(["launch", "job", "--", "true"]) == 0
    argv = started[0]
    assert not any(value.startswith("CODEX_THREAD_ID=") for value in argv)
    assert f"run claude:{CLAUDE_ID}" in argv[-1]


def transcript(tmp_path, *replies):
    """Write a Claude Code transcript whose assistant messages carry these texts."""
    path = tmp_path / "claude" / "projects" / "-w" / f"{TRANSCRIPT_ID}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [{"type": "user", "message": {"role": "user", "content": "go"}}]
    for reply in replies:
        lines.append({"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "tool_use", "name": "Bash", "input": {}}, {"type": "text", "text": reply}]}})
        lines.append({"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "tool_use", "name": "Bash", "input": {}}]}})
    path.write_text("\n".join(json.dumps(line) for line in lines) + "\nnot json\n")
    return path


@pytest.fixture
def claude_home(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    return tmp_path


def test_read_status_and_info_of_a_claude_session(waiter, claude_home, capsys):
    transcript(claude_home, "older", "Done: PR opened.\n\nDetails follow.")
    waiter()
    inbox.note_claim(CLAUDE_ID, ticket="example/project#42")
    assert ding.main(["read", f"claude:{CLAUDE_ID}"]) == 0
    assert capsys.readouterr().out == "Done: PR opened.\n\nDetails follow.\n"
    assert ding.main(["read", "--head", f"claude:{CLAUDE_ID}"]) == 0
    assert capsys.readouterr().out == "Done: PR opened.\n"
    assert ding.main(["status", f"claude:{CLAUDE_ID}"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["type"] == "waiting" and status["waiter_pid"] == os.getpid()
    assert ding.main(["info", f"claude:{CLAUDE_ID}"]) == 0
    info = json.loads(capsys.readouterr().out)
    assert info == {"id": f"claude:{CLAUDE_ID}", "name": None, "cwd": "/w", "status": info["status"],
                    "ticket": "example/project#42", "transcript_id": TRANSCRIPT_ID}


def test_read_of_a_claude_session_without_transcript_and_rename_refuse(capsys):
    inbox.note_claim(CLAUDE_ID)
    assert ding.main(["read", f"claude:{CLAUDE_ID}"]) == 1
    assert "no transcript recorded" in capsys.readouterr().err
    assert ding.main(["rename", f"claude:{CLAUDE_ID}", "--name", "x"]) == 1
    assert "rename works on Codex sessions only" in capsys.readouterr().err
    assert ding.main(["status", f"claude:{CLAUDE_ID}"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["type"] == "no-waiter" and status["minutes_without_waiter"] < 1


def test_waiter_records_its_stop_and_heartbeat(monkeypatch, capsys):
    monkeypatch.setattr(inbox, "HEARTBEAT_SECONDS", 0)
    threading.Timer(0.1, inbox.deliver, (CLAUDE_ID, "hi", "Orchestrator")).start()
    assert inbox.wait(CLAUDE_ID, poll=0.01) == 0
    record = inbox.recorded(CLAUDE_ID)
    assert record["seen_ns"] >= record["started_ns"] and record["stopped_ns"] >= record["seen_ns"]
    entry = inbox.session(CLAUDE_ID)
    assert not entry["listening"] and inbox.silent_minutes(entry, record["stopped_ns"] + 120e9) == 2


def test_board_lists_claude_sessions_under_the_repository(waiter, claude_home, monkeypatch, capsys):
    transcript(claude_home, "Working on the tests.\n\nMore.")
    waiter()
    inbox.note_claim(CLAUDE_ID, ticket="example/project#42")
    other = "local_aaaaaaaa-2222-4333-8444-555555555555"
    inbox.note_claim(other, ticket="example/project#7", cwd="/elsewhere")
    stale = "local_bbbbbbbb-2222-4333-8444-555555555555"
    inbox.note_claim(stale, ticket="example/project#8", cwd="/w")
    inbox._record(stale, claimed_ns=time.time_ns() - int(ding.CLAUDE_BOARD_HOURS * 3600e9) - 1)
    (claude_home / ".dkitchen.toml").write_text('repo = "example/project"\n')
    monkeypatch.setattr(ding, "repository_roots", lambda: [inbox.Path("/w")])
    monkeypatch.setattr(ding, "socket_path", lambda path: (_ for _ in ()).throw(ValueError("no socket")))
    monkeypatch.setattr(ding, "unwrapped_tasks", lambda **kwargs: [])
    assert ding.main(["board", "--no-issue-lookup"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[1].split("\t") == [f"claude:{CLAUDE_ID}", "/w", "waiting", "#42", "Working on the tests.", ""]
    assert len(lines) == 2


def test_board_without_app_server_or_claude_sessions_still_fails(monkeypatch, capsys):
    monkeypatch.setattr(ding, "repository_roots", lambda: [inbox.Path("/w")])
    monkeypatch.setattr(ding, "socket_path", lambda path: (_ for _ in ()).throw(ValueError("no socket")))
    monkeypatch.setattr(ding, "unwrapped_tasks", lambda **kwargs: [])
    assert ding.main(["board"]) == 1


def test_a_claude_owner_stays_working_between_waits(monkeypatch):
    monkeypatch.setattr(ding, "ticket_owners", lambda repo, number: [f"claude:{CLAUDE_ID}"])
    inbox.deliver(CLAUDE_ID, "relay", "Orchestrator")
    inbox.take(CLAUDE_ID)
    assert [owner["id"] for owner in ding.live_ticket_owners("example/project", 42, None)] == [f"claude:{CLAUDE_ID}"]
    assert not inbox.active(CLAUDE_ID, minutes=0)


def test_codex_owners_are_warned_about_when_app_server_is_missing(monkeypatch, capsys):
    monkeypatch.setattr(ding, "ticket_owners", lambda repo, number: [THREAD_ID])
    monkeypatch.setattr(ding, "socket_path", lambda path: (_ for _ in ()).throw(ValueError("no socket")))
    assert ding.live_ticket_owners("example/project", 42, None) == []
    assert "could not check the ticket's Codex owners" in capsys.readouterr().err


def test_messages_stay_unread_if_printing_fails():
    inbox.deliver(CLAUDE_ID, "keep me", "Orchestrator")

    class Broken:
        def write(self, text):
            raise BrokenPipeError

        def flush(self):
            pass

    with pytest.raises(BrokenPipeError):
        inbox.wait(CLAUDE_ID, block=False, out=Broken())
    assert [event["text"] for event in inbox.pending(CLAUDE_ID)] == ["keep me"]


def test_waiter_survives_a_momentary_liveness_probe(capsys):
    _, lock, _ = inbox.paths(CLAUDE_ID)
    lock.parent.mkdir(parents=True, exist_ok=True)
    probe = open(lock, "a+")  # noqa: SIM115 - released by the timer below
    fcntl.flock(probe.fileno(), fcntl.LOCK_EX)
    threading.Timer(0.2, probe.close).start()
    inbox.deliver(CLAUDE_ID, "hi", "Orchestrator")
    assert inbox.wait(CLAUDE_ID, block=True, poll=0.01) == 0
    assert "hi" in capsys.readouterr().out


def test_transcript_uuid_resolves_to_its_desktop_session(waiter):
    waiter()
    assert ding.resolve_target(TRANSCRIPT_ID, None, None) == f"claude:{CLAUDE_ID}"


def test_a_claim_counts_as_working_before_the_first_waiter():
    assert not inbox.active(CLAUDE_ID)
    inbox.note_claim(CLAUDE_ID)
    assert inbox.active(CLAUDE_ID)


def test_new_with_replace_tells_the_session_to_claim_with_replace(kitchen, capsys):
    kitchen("claude")
    assert ding.main(["new", "--issue", "42", "--message", "Go", "--replace"]) == 0
    assert "`ding claim example/project#42 --replace`" in capsys.readouterr().out


def test_run_registry_accepts_a_claude_session(tmp_path, capsys):
    record = tmp_path / "exit.jsonl"
    with ding.registered_run(f"claude:{CLAUDE_ID}", record):
        runs = ding.latest_runs()
    assert list(runs) == [f"claude:{CLAUDE_ID}"]
    assert "invalid run registry row" not in capsys.readouterr().err


@pytest.mark.parametrize("listening,state", [(True, "exited(0)"), (False, "notify_failed")])
def test_board_reads_a_claude_task_exit(waiter, tmp_path, capsys, listening, state):
    if listening:
        waiter()
    args = SimpleNamespace(record=str(tmp_path / "exit.jsonl"), thread_id=f"claude:{CLAUDE_ID}",
                           message="Task job exited", socket=None, progress=None)
    ding.run_task(args, ["true"])
    run = ding.latest_runs()[f"claude:{CLAUDE_ID}"]
    assert ding.run_state(run) == state
    assert "run evidence unavailable" not in capsys.readouterr().err


@pytest.fixture
def silent_owner(monkeypatch, tmp_path):
    """A ticket an in-progress Claude executor claimed 40 minutes ago, with no waiter since."""
    from dkitchen import config, watch
    inbox.note_claim(CLAUDE_ID, ticket="o/r#26", cwd="/w")
    inbox._record(CLAUDE_ID, claimed_ns=time.time_ns() - int(40 * 60e9))
    claim = {"id": 2600, "body": f"Status: in progress\nWaiting on: none\n\nClaude owner: {CLAUDE_ID}\n\n"
                                 f"Claude session: {CLAUDE_ID}\n", "created_at": "2026-11-12T10:00:00Z",
             "html_url": "https://github.com/o/r/issues/26#issuecomment-2600"}
    state = SimpleNamespace(issue={"number": 26, "state": "open", "comments": 1, "labels": [], "body": "Task"},
                            comments=[claim], config=config.Config(root=tmp_path, repo="o/r"))

    def gh(path):
        if path == "repos/o/r/issues/26":
            return state.issue
        if "/issues/26/comments?" in path:
            return state.comments
        raise AssertionError(path)

    monkeypatch.setattr(watch, "gh", gh)
    state.check = lambda reported=(), skip=(): watch.missing_waiters(state.config, "o/r", set(reported), set(skip))
    return state


def test_watch_reports_a_claude_executor_without_a_waiter(silent_owner):
    found = silent_owner.check()
    assert len(found) == 1 and found[0][2] == 2600
    assert f"#26 Claude Code executor {CLAUDE_ID} has run no `ding inbox --wait` for 40 minutes" in found[0][1]
    assert silent_owner.check(reported={2600}) == []
    assert silent_owner.check(skip={26}) == []


@pytest.mark.parametrize("change", ["listening", "recent", "done", "other_owner", "closed", "disabled", "repo"])
def test_watch_waiter_report_needs_every_condition(silent_owner, waiter, change):
    if change == "listening":
        waiter()
    elif change == "recent":
        inbox.note_claim(CLAUDE_ID)
    elif change == "done":
        silent_owner.comments[0]["body"] = silent_owner.comments[0]["body"].replace("in progress", "done")
    elif change == "other_owner":
        silent_owner.comments.append({"id": 2602, "body": f"Codex owner: {THREAD_ID}\n", "created_at": "x"})
    elif change == "closed":
        silent_owner.issue["state"] = "closed"
    elif change == "disabled":
        silent_owner.config = type(silent_owner.config)(root=silent_owner.config.root, repo="o/r",
                                                        watch=type(silent_owner.config.watch)(executor_listener_minutes=0))
    elif change == "repo":
        inbox.note_claim(CLAUDE_ID, ticket="o/other#26")
        inbox._record(CLAUDE_ID, claimed_ns=time.time_ns() - int(40 * 60e9))
    assert silent_owner.check() == []


def test_last_reply_reads_backwards_across_chunks_and_skips_sidechains(claude_home):
    path = transcript(claude_home, "first", "Final answer.")
    with path.open("a") as handle:
        handle.write(json.dumps({"type": "assistant", "isSidechain": True, "message": {
            "role": "assistant", "content": [{"type": "text", "text": "subagent report"}]}}) + "\n")
    assert inbox.last_reply(TRANSCRIPT_ID) == "Final answer."
    lines = path.read_bytes().split(b"\n")
    assert list(inbox._lines_backwards(path, chunk=7)) == lines[::-1]


def test_status_of_an_unknown_claude_session_is_an_error(capsys):
    assert ding.main(["status", f"claude:{CLAUDE_ID}"]) == 1
    assert "no inbox or record" in capsys.readouterr().err


def test_record_updates_merge_instead_of_overwriting():
    inbox.note_claim(CLAUDE_ID, ticket="o/r#26", cwd="/w")
    inbox._record(CLAUDE_ID, seen_ns=5)
    inbox.note_claim(CLAUDE_ID)
    record = inbox.recorded(CLAUDE_ID)
    assert record["ticket"] == "o/r#26" and record["cwd"] == "/w" and record["seen_ns"] == 5


def test_watch_skips_an_unreadable_ticket_and_old_records(silent_owner, monkeypatch, capsys):
    from dkitchen import watch
    monkeypatch.setattr(watch, "gh", lambda path: (_ for _ in ()).throw(RuntimeError("HTTP 404")))
    assert silent_owner.check() == []
    assert "could not check #26" in capsys.readouterr().err
    inbox._record(CLAUDE_ID, claimed_ns=time.time_ns() - int((watch.WAITER_LOOKBACK_DAYS * 1440 + 1) * 60e9))
    monkeypatch.setattr(watch, "gh", lambda path: pytest.fail("old records are not rechecked"))
    assert silent_owner.check() == []


AGY_ID = "aaaaaaaa-1111-4222-8333-444444444444"


def agy_transcript(app_data_dir, session_id, *replies):
    path = app_data_dir / "brain" / session_id / ".system_generated/logs/transcript.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [{"step_index": 0, "type": "USER_INPUT", "content": "hi"}]
    for idx, reply in enumerate(replies, 1):
        lines.append({"step_index": idx * 2 - 1, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "run_command"}]})
        lines.append({"step_index": idx * 2, "type": "PLANNER_RESPONSE", "content": reply})
    path.write_text("\n".join(json.dumps(line) for line in lines) + "\nnot json\n", encoding="utf-8")
    return path


def test_identity_recognizes_antigravity_after_codex_and_claude():
    assert inbox.current_session({"ANTIGRAVITY_CONVERSATION_ID": AGY_ID}) == ("agy", AGY_ID)
    assert inbox.current_session({"CLAUDE_CODE_SESSION_ID": TRANSCRIPT_ID,
                                  "ANTIGRAVITY_CONVERSATION_ID": AGY_ID}) == ("claude", TRANSCRIPT_ID)
    assert inbox.current_session({"CODEX_THREAD_ID": THREAD_ID,
                                  "ANTIGRAVITY_CONVERSATION_ID": AGY_ID}) == ("codex", THREAD_ID)
    assert inbox.current_session({"ANTIGRAVITY_CONVERSATION_ID": "not-a-uuid"}) is None


def test_agy_inbox_wait_read_status_info_and_bare_uuid(tmp_path, monkeypatch, capsys):
    app_data = tmp_path / "agy-data"
    agy_transcript(app_data, AGY_ID, "Older reply.", "Ready to review.\n\nSecond paragraph.")
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", AGY_ID)
    monkeypatch.setenv("ANTIGRAVITY_APP_DATA_DIR", str(app_data))

    results = []
    worker = threading.Thread(target=lambda: results.append(
        inbox.wait(AGY_ID, block=True, poll=0.02, kind="agy")))
    worker.start()
    deadline = time.monotonic() + 5
    while inbox.listener(AGY_ID) is None and time.monotonic() < deadline:
        time.sleep(0.01)

    recorded = inbox.listener(AGY_ID)
    assert recorded["kind"] == "agy" and recorded["app_data_dir"] == str(app_data)
    assert ding.resolve_target(AGY_ID, None, None) == f"agy:{AGY_ID}"
    assert ding.main(["read", f"agy:{AGY_ID}"]) == 0
    assert capsys.readouterr().out == "Ready to review.\n\nSecond paragraph.\n"
    assert ding.main(["read", "--head", f"agy:{AGY_ID}"]) == 0
    assert capsys.readouterr().out == "Ready to review.\n"
    assert ding.main(["status", f"agy:{AGY_ID}"]) == 0
    assert json.loads(capsys.readouterr().out)["type"] == "waiting"
    assert ding.main(["info", f"agy:{AGY_ID}"]) == 0
    info = json.loads(capsys.readouterr().out)
    assert info["id"] == f"agy:{AGY_ID}" and info["status"]["type"] == "waiting"

    assert ding.main(["send", f"agy:{AGY_ID}", "--from", "Orchestrator", "--message", "ping"]) == 0
    worker.join(5)
    assert results == [0]
    assert "ping" in capsys.readouterr().out


def test_send_read_status_info_run_by_role_and_auto_from(tmp_path, monkeypatch, capsys):
    from dkitchen import config
    app_data = tmp_path / "agy-data"
    agy_transcript(app_data, AGY_ID, "Design ruling ready.\n\nMore details.")
    (tmp_path / ".dkitchen.toml").write_text('repo = "example/project"\n', encoding="utf-8")
    loaded = config.Config(root=tmp_path, repo="example/project")
    monkeypatch.setattr(config, "load", lambda *args: loaded)

    # Orchestrator on Claude Code, Designer on agy.
    monkeypatch.setenv("CLAUDE_CODE_HOST_SESSION_ID", CLAUDE_ID)
    assert ding.main(["role", "take", "Orchestrator"]) == 0
    monkeypatch.delenv("CLAUDE_CODE_HOST_SESSION_ID")
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", AGY_ID)
    monkeypatch.setenv("ANTIGRAVITY_APP_DATA_DIR", str(app_data))
    assert ding.main(["role", "take", "Designer"]) == 0
    capsys.readouterr()

    # Record agy waiter as active.
    _, lock, info_path = inbox.paths(AGY_ID)
    lock.parent.mkdir(parents=True, exist_ok=True)
    info_path.write_text(json.dumps({"kind": "agy", "pid": os.getpid(), "cwd": str(tmp_path),
                                     "app_data_dir": str(app_data), "started_ns": time.time_ns()}))
    with open(lock, "a+") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        # Switch back to Claude Orchestrator and send to Designer by --role without explicit --from.
        monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID")
        monkeypatch.setenv("CLAUDE_CODE_HOST_SESSION_ID", CLAUDE_ID)
        assert ding.main(["send", "--role", "Designer", "--message", "first ping"]) == 0
        assert ding.main(["send", "--role", "Designer", "--supersede", "--message", "updated ping"]) == 0
        err = capsys.readouterr().err
        assert "withdrew 1 earlier unread message(s) from Orchestrator" in err
        assert [event["text"] for event in inbox.take(AGY_ID)] == ["[from Orchestrator]\nupdated ping"]

        assert ding.main(["read", "--head", "--role", "Designer"]) == 0
        assert capsys.readouterr().out == "Design ruling ready.\n"
        assert ding.main(["status", "--role", "Designer"]) == 0
        assert json.loads(capsys.readouterr().out)["type"] == "waiting"
        assert ding.main(["info", "--role", "Designer"]) == 0
        assert json.loads(capsys.readouterr().out)["id"] == f"agy:{AGY_ID}"

        record = tmp_path / "run.jsonl"
        assert ding.main(["run", "--role", "Designer", "--message", "done", "--record", str(record), "--",
                          "python3", "-c", "pass"]) == 0
        assert any("done" in event["text"] for event in inbox.take(AGY_ID))


def test_board_filters_standing_role_holders_without_ticket(tmp_path, waiter, claude_home, monkeypatch, capsys):
    from dkitchen import config
    transcript(claude_home, "Working on executor ticket.")
    waiter(CLAUDE_ID)
    inbox.note_claim(CLAUDE_ID, ticket="example/project#42", cwd="/w")

    # Standing role holder (agy) running inbox --wait in same repo, with no ticket.
    _, lock, info_path = inbox.paths(AGY_ID)
    info_path.write_text(json.dumps({"kind": "agy", "pid": os.getpid(), "cwd": "/w", "started_ns": time.time_ns()}))
    loaded = config.Config(root=tmp_path, repo="example/project")
    monkeypatch.setattr(config, "load", lambda *args: loaded)
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", AGY_ID)
    assert ding.main(["role", "take", "Designer"]) == 0
    capsys.readouterr()

    monkeypatch.setattr(ding, "repository_roots", lambda: [inbox.Path("/w")])
    monkeypatch.setattr(ding, "socket_path", lambda path: (_ for _ in ()).throw(ValueError("no socket")))
    monkeypatch.setattr(ding, "unwrapped_tasks", lambda **kwargs: [])
    with open(lock, "a+") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        assert ding.main(["board", "--no-issue-lookup"]) == 0
    out = capsys.readouterr().out
    assert f"claude:{CLAUDE_ID}" in out
    assert f"agy:{AGY_ID}" not in out


def test_claim_posts_agy_owner_and_session_and_records_inbox(tmp_path, monkeypatch, capsys):
    from dkitchen import config
    loaded = config.Config(root=tmp_path, repo="example/project")
    monkeypatch.setattr(config, "load", lambda *args: loaded)
    monkeypatch.setattr(ding, "live_ticket_owners", lambda repo, number, path: [])
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", AGY_ID)
    posted = []

    def fake_run(cmd, **kwargs):
        if cmd[:3] == ["gh", "issue", "comment"]:
            posted.append(kwargs["input"])
            return SimpleNamespace(returncode=0, stdout="https://github.com/example/project/issues/42#issuecomment-1\n", stderr="")
        return SimpleNamespace(returncode=1, stdout="", stderr="")

    monkeypatch.setattr(ding.subprocess, "run", fake_run)
    assert ding.main(["claim", "example/project#42"]) == 0
    assert posted and f"Agy owner: {AGY_ID}" in posted[0] and f"Agy session: {AGY_ID}" in posted[0]
    assert "ding inbox --wait" in capsys.readouterr().out
    record = inbox.recorded(AGY_ID)
    assert record["kind"] == "agy" and record["ticket"] == "example/project#42"


def test_send_does_not_guess_from_when_one_session_holds_two_roles(tmp_path, monkeypatch, capsys):
    from dkitchen import config
    loaded = config.Config(root=tmp_path, repo="example/project")
    monkeypatch.setattr(config, "load", lambda *args: loaded)
    monkeypatch.setenv("CLAUDE_CODE_HOST_SESSION_ID", CLAUDE_ID)
    assert ding.main(["role", "take", "Orchestrator"]) == 0
    assert ding.main(["role", "take", "Verifier"]) == 0
    monkeypatch.delenv("CLAUDE_CODE_HOST_SESSION_ID")
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", AGY_ID)
    assert ding.main(["role", "take", "Designer"]) == 0
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID")
    monkeypatch.setenv("CLAUDE_CODE_HOST_SESSION_ID", CLAUDE_ID)
    capsys.readouterr()

    assert ding.main(["send", "--role", "Designer", "--message", "hello"]) == ding.NO_LISTENER_EXIT
    assert [event["text"] for event in inbox.take(AGY_ID)] == ["hello"]
    assert ding.main(["send", "--role", "Designer", "positional hi"]) == ding.NO_LISTENER_EXIT
    assert [event["text"] for event in inbox.take(AGY_ID)] == ["positional hi"]


def designer_watch(tmp_path, monkeypatch, collect=lambda *args, **kwargs: []):
    """Run a Designer watch in the agy session that holds the role; returns (exit code, collect calls)."""
    from dkitchen import config, watch
    loaded = config.Config(root=tmp_path, repo="example/project")
    monkeypatch.setattr(config, "load", lambda *args: loaded)
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", AGY_ID)
    assert ding.main(["role", "take", "Designer"]) == 0
    calls = []
    monkeypatch.setattr(watch, "collect", lambda *args, **kwargs: calls.append(1) or collect(*args, **kwargs))
    monkeypatch.setattr(watch, "pr_wakes", lambda *args: ([], {}))
    args = SimpleNamespace(state=None, checkout=None, since=None, skip_issue=[], role="Designer",
                           interval=90, settle=0, stale_hours=6, stale_every=3600, max_errors=2, stalled_hours=48)
    return watch.watch(args, loaded), calls


def test_watch_exits_at_once_with_messages_already_in_its_inbox(tmp_path, monkeypatch, capsys):
    from dkitchen import watch
    inbox.deliver(AGY_ID, "[from Orchestrator]\nplease look at #42", "Orchestrator")
    monkeypatch.setattr(watch.time, "sleep", lambda seconds: pytest.fail("must not sleep"))
    code, calls = designer_watch(tmp_path, monkeypatch)
    out = capsys.readouterr().out
    assert code == 0 and calls == []
    assert "please look at #42" in out and "start the watch again" in out
    assert inbox.pending(AGY_ID) == []
    state = json.loads(watch.default_state("example/project", "Designer").read_text())
    assert state["since"] and state["seen"] == []  # the start is kept, so no GitHub item is skipped next time
    assert inbox.recorded(AGY_ID)["kind"] == "agy" and inbox.recorded(AGY_ID)["stopped_ns"]


def test_watch_holds_the_inbox_and_wakes_on_a_peer_message(tmp_path, monkeypatch, capsys):
    from dkitchen import watch
    outcomes = []

    def sleep(seconds):
        assert seconds <= watch.INBOX_POLL_SECONDS
        if not outcomes:
            outcomes.append(inbox.deliver(AGY_ID, "[from Verifier]\nfound a mismatch", "Verifier")["outcome"])

    monkeypatch.setattr(watch.time, "sleep", sleep)
    code, calls = designer_watch(tmp_path, monkeypatch)
    assert code == 0 and calls == [1]
    assert outcomes == ["inbox_queued"]
    assert "found a mismatch" in capsys.readouterr().out
    assert inbox.pending(AGY_ID) == [] and inbox.listener(AGY_ID) is None


def test_watch_prints_inbox_messages_with_a_github_batch(tmp_path, monkeypatch, capsys):
    from dkitchen import watch
    monkeypatch.setattr(watch.time, "sleep", lambda seconds: None)

    def collect(*args, **kwargs):
        inbox.deliver(AGY_ID, "peer note", "Verifier")
        return [(watch.now(), "matching comment", True)]

    code, _ = designer_watch(tmp_path, monkeypatch, collect)
    out = capsys.readouterr().out
    assert code == 0
    assert out.index("matching comment") < out.index("peer note") < out.index("start the watch again")
    assert inbox.pending(AGY_ID) == []


def test_watch_wakes_on_a_peer_message_in_the_middle_of_a_slow_poll(tmp_path, monkeypatch, capsys):
    from dkitchen import watch
    monkeypatch.setattr(watch, "INBOX_POLL_SECONDS", 0.01)
    polling, release = threading.Event(), threading.Event()

    def collect(*args, **kwargs):
        polling.set()
        assert release.wait(10), "the test never released the poll"
        return [(watch.now(), "late comment", True)]

    def send_when_polling():
        assert polling.wait(10)
        inbox.deliver(AGY_ID, "[from Verifier]\nurgent", "Verifier")

    sender = threading.Thread(target=send_when_polling)
    sender.start()
    try:
        code, _ = designer_watch(tmp_path, monkeypatch, collect)
    finally:
        release.set()
        sender.join()
    out = capsys.readouterr().out
    assert code == 0 and "urgent" in out and "late comment" not in out
    assert inbox.pending(AGY_ID) == [] and inbox.listener(AGY_ID) is None
    state = json.loads(watch.default_state("example/project", "Designer").read_text())
    assert state["seen"] == []  # the cut poll advanced nothing, so the next watch finds the comment again


def test_watch_raises_a_poll_error_from_its_poll_thread(tmp_path, monkeypatch, capsys):
    from dkitchen import watch
    monkeypatch.setattr(watch.time, "sleep", lambda seconds: None)

    def collect(*args, **kwargs):
        raise RuntimeError("gh: rate limited")

    code, calls = designer_watch(tmp_path, monkeypatch, collect)
    captured = capsys.readouterr()
    assert code == 2 and len(calls) == 2
    assert "gh: rate limited" in captured.err and "polls failed in a row" in captured.out


def test_watch_leaves_the_inbox_to_a_separate_waiter(tmp_path, monkeypatch, waiter, capsys):
    from dkitchen import watch
    waiter(AGY_ID)
    inbox.deliver(AGY_ID, "for the waiter", "Verifier")
    monkeypatch.setattr(watch.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(inbox.time, "sleep", lambda seconds: None)
    code, _ = designer_watch(tmp_path, monkeypatch, lambda *a, **k: [(watch.now(), "matching comment", True)])
    captured = capsys.readouterr()
    assert code == 0 and "for the waiter" not in captured.out
    assert "leaves messages to it" in captured.err
    assert len(inbox.pending(AGY_ID)) == 1


@pytest.fixture
def claude_designer(tmp_path, monkeypatch):
    (tmp_path / ".dkitchen.toml").write_text(
        'repo = "example/isolated-fixture"\n[roles.aliases]\nDesigner = ["Design"]\n')
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    monkeypatch.setenv("CLAUDE_CODE_HOST_SESSION_ID", CLAUDE_ID)
    assert ding.main(["role", "take", "Designer"]) == 0
    monkeypatch.delenv("CLAUDE_CODE_HOST_SESSION_ID")


@pytest.mark.parametrize("holders,changes", [((CLAUDE_ID, AGY_ID), 1), ((AGY_ID, CLAUDE_ID), 2)], ids=["AAB", "ABA"])
def test_send_role_rejects_stale_intent(claude_designer, holders, changes, monkeypatch, capsys):
    identities = {CLAUDE_ID: {"CLAUDE_CODE_HOST_SESSION_ID": CLAUDE_ID},
                  AGY_ID: {"ANTIGRAVITY_CONVERSATION_ID": AGY_ID}}
    append = ding.append_jsonl

    def take_after_intent(path, event):
        append(path, event)
        if event.get("event") == "send_intent":
            for holder in holders:
                env = {**os.environ, **identities[holder], "PYTHONPATH": str(Path(ding.__file__).parents[1])}
                result = subprocess.run([sys.executable, "-m", "dkitchen.ding", "role", "take", "Designer"],
                                        env=env, check=False, capture_output=True, text=True, timeout=10)
                assert result.returncode == 0, result.stderr
                assert event["client_message_id"] not in result.stdout

    with monkeypatch.context() as patch:
        patch.setattr(ding, "append_jsonl", take_after_intent)
        code = ding.main(["send", "--role", "Design", "--allow-no-listener", "--message", "late"])
    assert [[event["text"] for event in inbox.events(inbox.paths(session)[0]) if event["event"] == "message"]
            for session in (CLAUDE_ID, AGY_ID)] == [[], []]
    assert code == 1 and "not delivered" in capsys.readouterr().err
    intent, result = inbox.events(ding.run_registry().with_name("sent.jsonl"))
    assert (intent["event"], result["event"], result["outcome"]) == ("send_intent", "send_result", "failed")
    assert intent["client_message_id"] == result["client_message_id"]
    assert intent["thread_id"] == f"claude:{CLAUDE_ID}"
    assert (intent["repo"], intent["role"]) == ("example/isolated-fixture", "Designer")
    assert result["generation"] == intent["generation"]
    assert ding.main(["send", "--role", "Designer", "--allow-no-listener", "--message", "fresh"]) == 0
    fresh, = inbox.take(holders[-1])
    assert fresh["text"] == "fresh" and fresh["generation"] == intent["generation"] + changes


@pytest.mark.parametrize("also_verifier", [False, True], ids=["direct", "multi-role"])
def test_role_take_hands_over_only_its_own_mail(claude_designer, also_verifier, monkeypatch, capsys):
    if also_verifier:
        monkeypatch.setenv("CLAUDE_CODE_HOST_SESSION_ID", CLAUDE_ID)
        assert ding.main(["role", "take", "Verifier"]) == 0
        monkeypatch.delenv("CLAUDE_CODE_HOST_SESSION_ID")
        assert ding.main(["send", "--role", "Verifier", "--message", "verify"]) == ding.NO_LISTENER_EXIT
    assert ding.main(["send", f"claude:{CLAUDE_ID}", "--message", "private"]) == ding.NO_LISTENER_EXIT
    assert ding.main(["send", "--role", "Design", "--message", "design brief"]) == ding.NO_LISTENER_EXIT
    brief = inbox.pending(CLAUDE_ID)[-1]
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", AGY_ID)
    capsys.readouterr()
    assert ding.main(["role", "take", "Designer"]) == 0
    out = capsys.readouterr().out
    assert out.count(brief["id"]) == out.count("design brief") == 1
    assert "private" not in out and "verify" not in out
    assert (brief["repo"], brief["role"]) == ("example/isolated-fixture", "Designer")
    assert ding.main(["role", "take", "Designer"]) == 0
    assert brief["id"] not in capsys.readouterr().out and inbox.pending(AGY_ID) == []
    expected = ["verify", "private"] if also_verifier else ["private"]
    assert [message["text"] for message in inbox.take(CLAUDE_ID)] == expected


def test_role_run_notifies_the_holder_at_task_exit(claude_designer, monkeypatch, tmp_path):
    def finish(command, env):
        monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", AGY_ID)
        assert ding.main(["role", "take", "Designer"]) == 0
        (tmp_path / ".dkitchen.toml").write_text('repo = "example/other"\n')
        return 0, None

    monkeypatch.setattr(ding, "task_exit_code", finish)
    record = tmp_path / "run.jsonl"
    assert ding.main(["run", "--role", "Design", "--message", "done", "--record", str(record), "--", "true"]) == 0
    assert not inbox.pending(CLAUDE_ID)
    message, = inbox.take(AGY_ID)
    task, wake = inbox.events(record)
    assert task["thread_id"] == wake["thread_id"] == f"claude:{CLAUDE_ID}"
    assert wake["delivery_thread_id"] == f"agy:{AGY_ID}"
    assert message["id"] == wake["message_id"] == wake["client_message_id"] == task["client_message_id"]
    assert message["role"] == "Designer" and message["text"] == "done"


def test_role_run_keeps_child_exit_if_notification_log_fails(claude_designer, monkeypatch, tmp_path):
    def unavailable():
        raise OSError("cannot open sent log")

    monkeypatch.setattr(ding, "sent_log", unavailable)
    record = tmp_path / "run.jsonl"
    assert ding.main(["run", "--role", "Design", "--message", "done", "--record", str(record), "--",
                      sys.executable, "-c", "raise SystemExit(6)"]) == 6
    task, wake = inbox.events(record)
    assert task["exit_code"] == 6
    assert wake["outcome"] == "failed" and "cannot open sent log" in wake["error"]


def test_role_supersede_and_take_respect_repository_and_direct_address(claude_designer, monkeypatch, capsys):
    from dkitchen import config
    original = config.load()
    other = config.Config(root=original.root, repo="example/other")
    with monkeypatch.context() as env:
        env.setenv("CLAUDE_CODE_HOST_SESSION_ID", CLAUDE_ID)
        env.setattr(config, "load", lambda: other)
        assert ding.main(["role", "take", "Designer"]) == 0
        assert ding.main(["send", "--role", "Designer", "--from", "test", "other"]) == ding.NO_LISTENER_EXIT
    assert ding.main(["send", f"claude:{CLAUDE_ID}", "--from", "test", "private"]) == ding.NO_LISTENER_EXIT
    for text in ("early", "latest"):
        assert ding.main(["send", "--role", "Design", "--from", "test", "--supersede", text]) == ding.NO_LISTENER_EXIT
    assert [m["text"].splitlines()[-1] for m in inbox.pending(CLAUDE_ID)] == ["other", "private", "latest"]
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", AGY_ID)
    capsys.readouterr()
    assert ding.main(["role", "take", "Designer"]) == 0
    assert "latest" in capsys.readouterr().out
    assert [m["text"].splitlines()[-1] for m in inbox.take(CLAUDE_ID)] == ["other", "private"]


def test_handoff_and_waiter_do_not_print_the_same_message(claude_designer, monkeypatch, capsys):
    assert ding.main(["send", "--role", "Designer", "--message", "only once"]) == ding.NO_LISTENER_EXIT
    with inbox.listening(CLAUDE_ID) as poll:
        messages = poll()
        assert len(messages) == 1
        monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", AGY_ID)
        assert ding.main(["role", "take", "Designer"]) == 0
        inbox.show(CLAUDE_ID, messages, sys.stdout)
    assert capsys.readouterr().out.count("only once") == 1


@pytest.mark.parametrize("role, verifier", [("Verifier", "native-verifier"), ("Verifier", CLAUDE_ID),
                                           ("Designer", CLAUDE_ID)])
def test_slow_role_handoff_does_not_block_delivery(claude_designer, monkeypatch, capsys, role, verifier):
    sent = False

    def send_while_paused():
        nonlocal sent
        if sent:
            return
        sent = True
        result = subprocess.run([sys.executable, "-m", "dkitchen.ding", "send", "--role", role, "next message"],
                                capture_output=True, text=True, timeout=5, check=False,
                                env={**os.environ, "PYTHONPATH": str(Path(ding.__file__).parents[1])})
        assert result.returncode == ding.NO_LISTENER_EXIT, result.stderr

    monkeypatch.setenv("CLAUDE_CODE_HOST_SESSION_ID", verifier)
    assert ding.main(["role", "take", "Verifier"]) == 0
    monkeypatch.delenv("CLAUDE_CODE_HOST_SESSION_ID")
    assert ding.main(["send", "--role", "Designer", "large brief"]) == ding.NO_LISTENER_EXIT
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", AGY_ID)
    with monkeypatch.context() as patch:
        patch.setattr(sys.stdout, "flush", send_while_paused)
        assert ding.main(["role", "take", "Designer"]) == 0
    out = capsys.readouterr().out
    assert sent and out.count("large brief") == 1
    assert out.count("next message") == int(role == "Designer")
    assert len(inbox.take(verifier)) == int(role == "Verifier")
    assert not inbox.pending(CLAUDE_ID)


def test_role_handoff_can_retry_after_output_failure(claude_designer, monkeypatch, capsys):
    from dkitchen import config, roles
    assert ding.main(["send", "--role", "Designer", "retry me"]) == ding.NO_LISTENER_EXIT
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", AGY_ID)
    with monkeypatch.context() as patch:
        patch.setattr(sys.stdout, "flush", lambda: (_ for _ in ()).throw(BrokenPipeError()))
        with pytest.raises(BrokenPipeError):
            roles.take("Designer", config.load())
    assert roles.target("Designer", config.load()) == f"claude:{CLAUDE_ID}"
    capsys.readouterr()
    assert ding.main(["role", "take", "Designer"]) == 0
    assert "retry me" in capsys.readouterr().out
    assert inbox.pending(CLAUDE_ID) == []


def legacy_message(session_id, text):
    path = inbox.paths(session_id)[0]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"event": "message", "id": "old", "sender": "Orchestrator",
                                "text": text, "time_ns": 1}) + "\n")


def test_role_take_hands_over_unread_messages(tmp_path, monkeypatch, capsys):
    from dkitchen import config
    loaded = config.Config(root=tmp_path, repo="example/project")
    monkeypatch.setattr(config, "load", lambda *args: loaded)
    monkeypatch.setenv("CLAUDE_CODE_HOST_SESSION_ID", CLAUDE_ID)
    assert ding.main(["role", "take", "Designer"]) == 0
    legacy_message(CLAUDE_ID, "sent before the handover")
    monkeypatch.delenv("CLAUDE_CODE_HOST_SESSION_ID")
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", AGY_ID)
    capsys.readouterr()
    assert ding.main(["role", "take", "Designer"]) == 0
    out = capsys.readouterr().out
    assert "1 unread message(s) the previous holder never read" in out and "sent before the handover" in out
    assert inbox.pending(CLAUDE_ID) == []


def test_role_take_keeps_the_inbox_of_a_holder_with_another_role(tmp_path, monkeypatch, capsys):
    from dkitchen import config
    loaded = config.Config(root=tmp_path, repo="example/project")
    monkeypatch.setattr(config, "load", lambda *args: loaded)
    monkeypatch.setenv("CLAUDE_CODE_HOST_SESSION_ID", CLAUDE_ID)
    assert ding.main(["role", "take", "Designer"]) == 0
    assert ding.main(["role", "take", "Verifier"]) == 0
    legacy_message(CLAUDE_ID, "for the verifier")
    monkeypatch.delenv("CLAUDE_CODE_HOST_SESSION_ID")
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", AGY_ID)
    assert ding.main(["role", "take", "Designer"]) == 0
    assert "never read" not in capsys.readouterr().out
    assert len(inbox.pending(CLAUDE_ID)) == 1


def test_orchestrator_watch_reports_a_role_that_leaves_messages_unread(tmp_path, monkeypatch, waiter):
    from dkitchen import config, watch
    loaded = config.Config(root=tmp_path, repo="example/project")
    monkeypatch.setattr(config, "load", lambda *args: loaded)
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", AGY_ID)
    assert ding.main(["role", "take", "Designer"]) == 0
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID")
    monkeypatch.setenv("CLAUDE_CODE_HOST_SESSION_ID", CLAUDE_ID)
    assert ding.main(["role", "take", "Orchestrator"]) == 0
    inbox.deliver(AGY_ID, "private", "Orchestrator")
    assert ding.main(["send", "--role", "Designer", "old"]) == ding.NO_LISTENER_EXIT
    message_id = inbox.pending(AGY_ID)[-1]["id"]
    inbox.deliver(CLAUDE_ID, "the orchestrator's own inbox is not checked", "Designer")
    assert watch.unread_roles(loaded, "example/project", set()) == []  # not yet past the threshold
    real_time_ns = time.time_ns
    monkeypatch.setattr(watch.time, "time_ns", lambda: real_time_ns() + int(31 * 60e9))
    found = watch.unread_roles(loaded, "example/project", set())
    assert [item[2] for item in found] == [message_id]
    assert f"Designer (agy:{AGY_ID}) has 1 unread ding message(s)" in found[0][1]
    assert watch.unread_roles(loaded, "example/project", {message_id}) == []
    waiter(AGY_ID)
    assert watch.unread_roles(loaded, "example/project", set()) == []


def test_inbox_wait_on_another_sessions_bare_id_does_not_take_the_callers_kind(monkeypatch):
    assert inbox._waiter_kind(CLAUDE_ID, None, None, {"ANTIGRAVITY_CONVERSATION_ID": AGY_ID}) == "claude"
    assert inbox._waiter_kind(AGY_ID, None, None, {"ANTIGRAVITY_CONVERSATION_ID": AGY_ID}) == "agy"


def test_board_hides_standing_holders_of_every_repository(tmp_path, monkeypatch):
    from dkitchen import config
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", AGY_ID)
    loaded = config.Config(root=tmp_path, repo="other/repo")
    monkeypatch.setattr(config, "load", lambda *args: loaded)
    assert ding.main(["role", "take", "Designer"]) == 0
    monkeypatch.setattr(config, "load", lambda *args: (_ for _ in ()).throw(OSError("outside a repo")))
    assert ding.standing_holder_ids() == {AGY_ID}


def test_current_session_prefers_nearest_host_ancestor_over_stale_env(tmp_path, monkeypatch):
    def write_proc(chain):
        proc = tmp_path / f"proc_{len(list(tmp_path.iterdir()))}"
        for pid, ppid, argv in chain:
            entry = proc / str(pid)
            entry.mkdir(parents=True)
            entry.joinpath("stat").write_text(f"{pid} (proc) S {ppid} 0 0 0\n")
            entry.joinpath("cmdline").write_bytes(b"\0".join(part.encode() for part in argv) + b"\0")
        return proc

    monkeypatch.setenv("CLAUDE_CODE_HOST_SESSION_ID", CLAUDE_ID)
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", AGY_ID)

    # agy CLI running inside tmux that inherited stale CLAUDE_CODE_* env vars.
    agy_in_tmux = write_proc([
        (30, 20, ["python3", "ding"]),
        (20, 10, ["/root/.local/bin/agy"]),
        (10, 5, ["tmux"]),
        (5, 1, ["/root/.claude/remote/ccd-cli/2.1/claude"]),
    ])
    monkeypatch.setattr(inbox, "PROC", agy_in_tmux)
    monkeypatch.setattr(os, "getpid", lambda: 30)
    assert inbox.current_session() == ("agy", AGY_ID)

    # Antigravity Desktop SSH hub language_server.
    agy_hub = write_proc([
        (30, 20, ["python3", "ding"]),
        (20, 1, ["/root/.antigravity-hub-server/bin/2.38/language_server", "--override_ide_name", "antigravity"]),
    ])
    monkeypatch.setattr(inbox, "PROC", agy_hub)
    assert inbox.current_session() == ("agy", AGY_ID)

    # Claude Code running inside an agy shell.
    claude_in_agy = write_proc([
        (30, 20, ["python3", "ding"]),
        (20, 10, ["node", "/lib/@anthropic-ai/claude-code/cli.js"]),
        (10, 1, ["/root/.local/bin/agy"]),
    ])
    monkeypatch.setattr(inbox, "PROC", claude_in_agy)
    assert inbox.current_session() == ("claude", CLAUDE_ID)


def test_current_session_ps_ancestor_fallback_when_proc_absent(monkeypatch):
    real_is_dir = Path.is_dir
    monkeypatch.setattr(Path, "is_dir", lambda self: False if self == Path("/proc") else real_is_dir(self))
    monkeypatch.setattr(inbox, "PROC", Path("/proc"))
    monkeypatch.setattr(os, "getpid", lambda: 30)
    monkeypatch.setenv("CLAUDE_CODE_HOST_SESSION_ID", CLAUDE_ID)
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", AGY_ID)

    table = {
        "30": "20 python3 ding",
        "20": "10 /Applications/Antigravity.app/Contents/Resources/bin/language_server --override_ide_name antigravity",
        "10": "1 /Users/me/.local/bin/claude",
    }
    seen_args = []

    def fake_ps(argv, **kwargs):
        seen_args.append(argv)
        line = table.get(argv[-1], "")
        return subprocess.CompletedProcess(argv, 0 if line else 1, stdout=f"  {line}\n" if line else "", stderr="")

    monkeypatch.setattr(inbox.subprocess, "run", fake_ps)
    assert inbox.current_session() == ("agy", AGY_ID)
    assert seen_args[0][:4] == ["ps", "-ww", "-o", "ppid=,args="]

    table["20"] = "10 /opt/homebrew/bin/codex"
    monkeypatch.setenv("CODEX_THREAD_ID", THREAD_ID)
    assert inbox.current_session() == ("codex", THREAD_ID)

    # Shell -c commands (whose arguments may name a repo path like /Users/me/claude) are skipped to reach the real parent.
    monkeypatch.delenv("CODEX_THREAD_ID")
    table["30"] = "25 python3 ding"
    table["25"] = "20 zsh -lc cd /Users/me/claude && ding role take Designer"
    table["20"] = "1 /Applications/Antigravity.app/Contents/Resources/bin/language_server --override_ide_name antigravity"
    assert inbox.current_session() == ("agy", AGY_ID)

    # Direct shell script wrappers (`sh /path/to/claude`, without -c) still match.
    table["25"] = "20 sh /usr/local/bin/claude"
    assert inbox.current_session() == ("claude", CLAUDE_ID)

    # Graceful fallback to default priority when ps encounters a PID cycle or fails.
    table.clear()
    table["30"] = "20 python3 ding"
    table["20"] = "30 helper"
    monkeypatch.setenv("CODEX_THREAD_ID", THREAD_ID)
    assert inbox.current_session() == ("codex", THREAD_ID)

    monkeypatch.setattr(inbox.subprocess, "run", lambda argv, **kw: subprocess.CompletedProcess(argv, 1, "", "err"))
    assert inbox.current_session() == ("codex", THREAD_ID)


def test_watch_refused_before_lock_never_touches_inbox(tmp_path, monkeypatch, capsys):
    from dkitchen import config, watch
    loaded = config.Config(root=tmp_path, repo="example/project")
    monkeypatch.setattr(config, "load", lambda *args: loaded)
    monkeypatch.setenv("CLAUDE_CODE_HOST_SESSION_ID", CLAUDE_ID)
    assert ding.main(["role", "take", "Designer"]) == 0
    monkeypatch.delenv("CLAUDE_CODE_HOST_SESSION_ID")
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", AGY_ID)
    capsys.readouterr()

    args = SimpleNamespace(state=tmp_path / "watch.json", checkout=tmp_path, since=None, skip_issue=[],
                           role="Designer", interval=90, settle=0, stale_hours=6, stale_every=3600,
                           max_errors=2, stalled_hours=48)
    assert watch.watch(args, loaded) == 3
    assert not inbox.known(AGY_ID)

    # Same holder starting a duplicate watch on a locked state file exits 3 immediately without inbox warning.
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID")
    monkeypatch.setenv("CLAUDE_CODE_HOST_SESSION_ID", CLAUDE_ID)
    lock_path = (tmp_path / "watch.json").with_suffix(".lock")
    with open(lock_path, "w") as held:
        fcntl.flock(held.fileno(), fcntl.LOCK_EX)
        started = time.monotonic()
        assert watch.watch(args, loaded) == 3
        elapsed = time.monotonic() - started
    err = capsys.readouterr().err
    assert "another watch is using" in err
    assert "ding inbox --wait" not in err
    assert elapsed < 1.0 and not inbox.known(CLAUDE_ID)


def test_agy_owner_session_outbound_and_watch_missing_waiter(tmp_path, monkeypatch):
    from dkitchen import config, outbound, watch
    loaded = config.Config(root=tmp_path, repo="o/r", code="o/code")
    body = f"Status: in progress\nWaiting on: none\nKey numbers: 1\nNext: run\n\nAgy owner: `{AGY_ID}`\n\nAgy session: {AGY_ID}\n"
    assert ding.owner_references(body) == [f"agy:{AGY_ID}"]
    assert ding.valid_owner(f"agy:{AGY_ID}") == f"agy:{AGY_ID}"
    assert watch.signer(body, loaded) == loaded.roles.executor
    assert any("Agy owner:" in item for item in outbound.leaks(loaded, body, set()))
    assert any("Agy session:" in item for item in outbound.leaks(loaded, body, set()))
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", AGY_ID)
    assert outbound.signer(loaded, None) == f"Agy session: {AGY_ID}"

    # Silent agy executor wakes orchestrator's missing_waiters check.
    inbox.note_claim(AGY_ID, kind="agy", ticket="o/r#42", cwd=str(tmp_path))
    inbox._record(AGY_ID, claimed_ns=time.time_ns() - int(45 * 60e9))
    issue = {"number": 42, "state": "open", "comments": 1, "labels": [], "body": "ticket"}
    comment = {"id": 9901, "body": body, "html_url": "https://github.com/o/r/issues/42#issuecomment-9901"}
    monkeypatch.setattr(watch, "gh", lambda path: issue)
    monkeypatch.setattr(watch, "comments_backwards", lambda repo, iss: [comment])
    found = watch.missing_waiters(loaded, "o/r", set(), set())
    assert len(found) == 1 and f"Antigravity executor {AGY_ID}" in found[0][1]


def test_new_executor_agy_desktop_creates_conversation_with_config_and_overrides(tmp_path, monkeypatch, capsys):
    from dkitchen import agy, config
    work = tmp_path / "wt42"
    work.mkdir()
    (tmp_path / ".dkitchen.toml").write_text(
        'repo = "example/project"\n[executor]\ndefault = "agy"\nagy_model = "gemini-4-neon-high"\nagy_project = "proj-from-toml"\n',
        encoding="utf-8",
    )
    loaded = config.load(tmp_path)
    monkeypatch.setattr(config, "load", lambda *args: loaded)
    monkeypatch.setattr(ding, "live_ticket_owners", lambda repo, number, path: [])
    monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", "localhost:45255")
    monkeypatch.setenv("ANTIGRAVITY_CSRF_TOKEN", "tok-123")
    monkeypatch.setenv("ANTIGRAVITY_PROJECT_ID", "proj-from-env")

    calls = []

    class FakeResp:
        def __init__(self, payload):
            self.payload = payload

        def read(self):
            return json.dumps(self.payload).encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(req, timeout=15):
        body = json.loads(req.data.decode("utf-8"))
        calls.append((req.full_url, dict(req.header_items()), body))
        return FakeResp({"conversation": {"id": AGY_ID, "annotations": {"title": body.get("title")}}})

    monkeypatch.setattr(agy.urllib.request, "urlopen", fake_urlopen)
    assert ding.main(["new", "--cwd", str(work), "--issue", "42", "--name", "Ablation", "--message", "Run eval."]) == 0
    assert capsys.readouterr().out.strip() == f"agy:{AGY_ID}"
    url, headers, body = calls[0]
    assert url == "http://localhost:45255/product.v1.ConversationService/CreateConversation"
    assert headers["X-antigravity-csrf-token"] == "tok-123"
    assert body["projectId"] == "proj-from-toml"
    assert body["model"] == "gemini-4-neon-high"
    assert body["title"] == "【#42】Ablation"
    assert "dkitchen" in body["tags"] and "issue:42" in body["tags"]
    assert f"Work in {work.resolve()}." in body["prompt"][0]["text"]
    assert "ding claim example/project#42" in body["prompt"][0]["text"]
    rec = inbox.recorded(AGY_ID)
    assert rec["kind"] == "agy" and rec["ticket"] == "example/project#42" and rec["title"] == "【#42】Ablation"

    # CLI --model and --project override .dkitchen.toml values.
    assert ding.main(["new", "--cwd", str(work), "--executor", "agy", "--model", "claude-opus-5-5-high",
                      "--project", "proj-cli", "--name", "One-off", "--message", "Check."]) == 0
    assert calls[1][2]["model"] == "claude-opus-5-5-high"
    assert calls[1][2]["projectId"] == "proj-cli"


def test_new_executor_agy_fallbacks_tmux_and_print(tmp_path, monkeypatch, capsys):
    from dkitchen import agy, config
    work = tmp_path / "wt57"
    work.mkdir()
    loaded = config.Config(root=tmp_path, repo="example/project",
                           executor=config.Executor(default="agy", agy_model="gemini-4-neon-high", agy_project="proj-1",
                                                    agy_fallback="tmux"))
    monkeypatch.setattr(config, "load", lambda *args: loaded)
    monkeypatch.setattr(ding, "live_ticket_owners", lambda repo, number, path: [])
    monkeypatch.setattr(agy.shutil, "which", lambda name: f"/usr/bin/{name}")
    launched = []

    def fake_run(cmd, **kwargs):
        launched.append(cmd)
        if "has-session" in cmd:
            return SimpleNamespace(returncode=1, stdout="", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(agy.subprocess, "run", fake_run)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    assert ding.main(["new", "--cwd", str(work), "--issue", "57", "--name", "Run", "--message", "Do work."]) == 0
    captured = capsys.readouterr()
    assert captured.out == ""  # stdout carries a ding address, and the tmux session has none until it claims
    assert "ding-agy-issue57" in captured.err and "'#57'" in captured.err
    tmux_cmd = launched[-1]
    assert tmux_cmd[:6] == ["/usr/bin/tmux", "new-session", "-d", "-s", "ding-agy-issue57", "-c"]
    assert "unset CLAUDE_CODE_HOST_SESSION_ID" in " ".join(tmux_cmd)
    assert "ORCA_AGENT_SESSION_ID ORCA_STRUCTURED_SESSION" in " ".join(tmux_cmd)
    assert "ANTIGRAVITY_CONVERSATION_ID" in " ".join(tmux_cmd)
    assert "--mode" in tmux_cmd and "auto" in tmux_cmd and "--dangerously-skip-permissions" in tmux_cmd
    assert "--model" in tmux_cmd and "gemini-4-neon-high" in tmux_cmd
    assert json.loads(tmux_cmd[tmux_cmd.index("--settings") + 1]) == {"trustedWorkspaces": [str(work.resolve())]}
    assert tmux_cmd[tmux_cmd.index("--project") + 1] == "proj-1"
    prompt_file = Path(tmux_cmd[tmux_cmd.index("ding-agy") + 1])
    assert "Do work." in prompt_file.read_text()  # the runner deletes it once read; the fake tmux never ran it
    assert 'rm -f "$1"' in " ".join(tmux_cmd)

    # Without a ticket, nothing could ever address the tmux session, so new refuses before launching.
    launched.clear()
    with pytest.raises(SystemExit):
        ding.main(["new", "--cwd", str(work), "--name", "Run", "--message", "Do work."])
    assert "--issue or --parent is required" in capsys.readouterr().err and launched == []

    # agy_fallback = "print" prints first message without invoking tmux.
    launched.clear()
    print_cfg = config.Config(root=tmp_path, repo="example/project",
                              executor=config.Executor(default="agy", agy_fallback="print"))
    monkeypatch.setattr(config, "load", lambda *args: print_cfg)
    assert ding.main(["new", "--cwd", str(work), "--issue", "57", "--message", "Do work."]) == 0
    captured = capsys.readouterr()
    assert "Do work." in captured.out and f"Work in {work.resolve()}." in captured.out
    assert "agy_fallback" in captured.err and launched == []


def test_agy_rename_status_info_and_board_enrichment_with_graceful_fallback(tmp_path, monkeypatch, capsys):
    from dkitchen import agy
    work = tmp_path / "repo"
    work.mkdir()
    inbox.note_claim(AGY_ID, kind="agy", ticket="example/project#42", cwd=str(work), title="Old title")
    # Outside Antigravity: rename refuses clearly, status/info still work from local inbox.
    assert ding.main(["rename", f"agy:{AGY_ID}", "--name", "New title"]) == 1
    assert "ConversationService" in capsys.readouterr().err
    assert ding.main(["info", f"agy:{AGY_ID}"]) == 0
    info_offline = json.loads(capsys.readouterr().out)
    assert info_offline["id"] == f"agy:{AGY_ID}" and info_offline["name"] == "Old title"

    # Inside Antigravity: rename updates via ConversationService, status/info/board enrich from GetConversation.
    monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", "localhost:45255")
    monkeypatch.setenv("ANTIGRAVITY_CSRF_TOKEN", "tok-123")
    conv_state = {"annotations": {"title": "Old title", "archived": False}, "state": {"runState": "RUN_STATE_RUNNING"}}

    def fake_rename(cid, title, **kwargs):
        conv_state["annotations"]["title"] = title
        return conv_state

    monkeypatch.setattr(agy, "rename_conversation", fake_rename)
    monkeypatch.setattr(agy, "get_conversation", lambda cid, **kwargs: conv_state)
    assert ding.main(["rename", f"agy:{AGY_ID}", "--name", "【#42】Renamed"]) == 0
    assert capsys.readouterr().out.strip() == f"agy:{AGY_ID}"

    assert ding.main(["status", f"agy:{AGY_ID}"]) == 0
    st = json.loads(capsys.readouterr().out)
    assert st["type"] == "active" and st["run_state"] == "RUN_STATE_RUNNING" and st["archived"] is False

    assert ding.main(["info", f"agy:{AGY_ID}"]) == 0
    info = json.loads(capsys.readouterr().out)
    assert info["name"] == "【#42】Renamed" and info["status"]["type"] == "active"

    monkeypatch.setattr(ding, "repository_roots", lambda: [work.resolve()])
    monkeypatch.setattr(ding, "socket_path", lambda path: (_ for _ in ()).throw(ValueError("no socket")))
    monkeypatch.setattr(ding, "unwrapped_tasks", lambda **kwargs: [])
    assert ding.main(["board", "--no-issue-lookup"]) == 0
    board_out = capsys.readouterr().out
    assert "【#42】Renamed" in board_out and "\tactive\t" in board_out

    # Archived Desktop conversation disappears from default board.
    conv_state["annotations"]["archived"] = True
    assert ding.main(["board", "--no-issue-lookup"]) == 1  # no remaining sessions and no App Server


def test_agy_archived_unblocks_close_and_close_auto_archives(tmp_path, monkeypatch, capsys):
    from dkitchen import agy, config, copies
    inbox.note_claim(AGY_ID, kind="agy", ticket="example/project#42", cwd=str(tmp_path))
    monkeypatch.setattr(ding, "ticket_owners", lambda repo, number: [f"agy:{AGY_ID}"])
    monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", "localhost:45255")
    monkeypatch.setenv("ANTIGRAVITY_CSRF_TOKEN", "tok-123")

    # Unarchived + recently claimed -> still counts as live owner.
    monkeypatch.setattr(agy, "get_conversation", lambda cid, **kw: {
        "annotations": {"title": "【#42】Run", "archived": False}, "state": {"runState": "RUN_STATE_IDLE"},
    })
    assert [owner["id"] for owner in ding.live_ticket_owners("example/project", 42, None)] == [f"agy:{AGY_ID}"]

    # Archived -> no longer live!
    monkeypatch.setattr(agy, "get_conversation", lambda cid, **kw: {
        "annotations": {"title": "【#42】Run", "archived": True}, "state": {"runState": "RUN_STATE_IDLE"},
    })
    assert ding.live_ticket_owners("example/project", 42, None) == []

    # Past ACTIVE_MINUTES with no waiter, a conversation still running its turn keeps the ticket.
    inbox._record(AGY_ID, claimed_ns=time.time_ns() - int(45 * 60e9))
    monkeypatch.setattr(agy, "get_conversation", lambda cid, **kw: {
        "annotations": {"title": "【#42】Run", "archived": False}, "state": {"runState": "RUN_STATE_RUNNING"},
    })
    assert ding.live_ticket_owners("example/project", 42, None) == [{"id": f"agy:{AGY_ID}", "name": "【#42】Run"}]

    # When close runs after a non-archived session timed out past ACTIVE_MINUTES, close auto-archives it.
    monkeypatch.setattr(agy, "get_conversation", lambda cid, **kw: {
        "annotations": {"title": "【#42】Run", "archived": False}, "state": {"runState": "RUN_STATE_IDLE"},
    })
    archived = []
    monkeypatch.setattr(agy, "archive_conversation", lambda cid, **kw: archived.append(cid) or {})
    monkeypatch.setattr(copies, "call", lambda settings, *cmd: SimpleNamespace(returncode=0, stdout="", stderr=""))
    loaded = config.Config(root=tmp_path, repo="example/project")
    args = SimpleNamespace(ticket=42, comment=None, dry_run=False, socket=None)
    assert copies.close(args, loaded) == 0
    assert archived == [f"agy:{AGY_ID}"]
    assert f"archived agy:{AGY_ID}" in capsys.readouterr().out


def test_executor_agy_config_validation(tmp_path):
    from dkitchen import config
    (tmp_path / ".dkitchen.toml").write_text(
        'repo = "o/r"\n[executor]\ndefault = "agy"\nagy_model = "gemini-4-neon-high"\nagy_project = "p1"\nagy_fallback = "print"\n',
        encoding="utf-8",
    )
    loaded = config.load(tmp_path)
    assert loaded.executor == config.Executor(default="agy", agy_model="gemini-4-neon-high",
                                              agy_project="p1", agy_fallback="print")
    (tmp_path / ".dkitchen.toml").write_text('[executor]\nagy_fallback = "nope"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="agy_fallback"):
        config.load(tmp_path)
    (tmp_path / ".dkitchen.toml").write_text('[executor]\nagy_model = "a\\nb"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="agy_model"):
        config.load(tmp_path)


def test_last_read_scans_backwards_across_large_inbox(tmp_path, monkeypatch):
    root = tmp_path / "inbox"
    root.mkdir()
    inbox_file, _, _ = inbox.paths("large-session", root)
    lines = [json.dumps({"event": "read", "ids": ["m0"], "time_ns": 100})]
    lines += [json.dumps({"event": "message", "id": f"m{i}", "text": "x" * 200}) for i in range(600)]
    lines.append(json.dumps({"event": "read", "ids": ["m1"], "time_ns": 999}))
    lines.append(json.dumps({"event": "message", "id": "m_tail", "text": "after"}))
    inbox_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

    parsed = []
    real_loads = inbox.json.loads
    monkeypatch.setattr(inbox.json, "loads", lambda s, *a, **kw: parsed.append(s) or real_loads(s, *a, **kw))
    assert inbox.last_read("large-session", root) == 999
    assert len(parsed) == 1


def test_sessions_prefilter_skips_old_and_unrelated_but_keeps_live_lock_waiter(tmp_path, monkeypatch):
    import fcntl
    import os
    root = tmp_path / "inbox"
    root.mkdir()
    repo = (tmp_path / "repo").resolve()
    sub = repo / "sub"
    other = (tmp_path / "other").resolve()
    sub.mkdir(parents=True)
    other.mkdir()

    now_ns = time.time_ns()
    old_ns = now_ns - int(48 * 3600e9)
    cutoff_s = (now_ns - int(24 * 3600e9)) / 1e9

    def write_waiter(sid: str, data: dict):
        _, _, info = inbox.paths(sid, root)
        info.write_text(json.dumps(data) + "\n", encoding="utf-8")

    write_waiter("recent-same", {"cwd": str(sub), "started_ns": now_ns})
    write_waiter("old-same", {"cwd": str(repo), "stopped_ns": old_ns})
    old_jsonl, stale_lock, _ = inbox.paths("old-same", root)
    old_jsonl.write_text(json.dumps({"event": "read", "ids": ["1"], "time_ns": old_ns}) + "\n", encoding="utf-8")
    stale_lock.write_text("", encoding="utf-8")
    os.utime(old_jsonl, (old_ns / 1e9, old_ns / 1e9))

    write_waiter("unrelated-repo", {"cwd": str(other), "started_ns": now_ns})
    _, unrelated_lock, _ = inbox.paths("unrelated-repo", root)
    unrelated_lock.write_text("", encoding="utf-8")

    write_waiter("locked-old", {"cwd": str(repo), "stopped_ns": 0})
    _, live_lock, _ = inbox.paths("locked-old", root)
    live_lock.write_text("", encoding="utf-8")

    write_waiter("recent-jsonl", {"cwd": str(repo), "stopped_ns": old_ns})
    fresh_jsonl, _, _ = inbox.paths("recent-jsonl", root)
    fresh_jsonl.write_text(json.dumps({"event": "read", "ids": ["2"], "time_ns": now_ns}) + "\n", encoding="utf-8")

    read_checked, lock_checked = [], []
    real_last_read = inbox.last_read
    real_listener = inbox.listener
    monkeypatch.setattr(inbox, "last_read", lambda sid, r=None: read_checked.append(sid) or real_last_read(sid, r))
    monkeypatch.setattr(inbox, "listener", lambda sid, r=None: lock_checked.append(sid) or real_listener(sid, r))

    with live_lock.open("r+") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            found = inbox.sessions(root, cwds={str(repo)}, since=cutoff_s)
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    by_id = {entry["id"]: entry for entry in found}
    assert set(by_id) == {"recent-same", "locked-old", "recent-jsonl"}
    assert by_id["locked-old"]["listening"] is True
    assert "old-same" not in read_checked
    assert lock_checked.count("locked-old") == 1
    assert lock_checked.count("recent-jsonl") == 1
    assert "unrelated-repo" not in read_checked and "unrelated-repo" not in lock_checked


def test_by_transcript_prechecks_before_json_parse(tmp_path, monkeypatch):
    root = tmp_path / "inbox"
    root.mkdir()
    for sid, tid, started in [("s1", "t-other-1", 10), ("s2", "t-other-2", 20), ("s3", "t-target", 30)]:
        _, _, info = inbox.paths(sid, root)
        info.write_text(json.dumps({"transcript_id": tid, "started_ns": started}) + "\n", encoding="utf-8")

    parsed = []
    real_loads = inbox.json.loads
    monkeypatch.setattr(inbox.json, "loads", lambda s, *a, **kw: parsed.append(s) or real_loads(s, *a, **kw))
    assert inbox.by_transcript("t-target", root) == "s3"
    assert len(parsed) == 1



@pytest.fixture
def orca_bot(claude_designer, monkeypatch):
    from dkitchen import orca

    def identity():
        assert orca.in_orca()
        return orca.Binding(orca.local_host(), os.environ["ORCA_AGENT_SESSION_ID"], "home")

    monkeypatch.setattr(orca, "verify", lambda bot: identity())
    monkeypatch.setattr(orca, "current", identity)
    monkeypatch.setattr(orca, "available", lambda binding: False)
    monkeypatch.setattr(orca, "_metadata", lambda *a, **kw: pytest.fail("unexpected Orca CLI call"))

    def register(session="bot", role="Verifier"):
        monkeypatch.setenv("ORCA_AGENT_SESSION_ID", session)
        assert ding.main(["role", "take", role, "--via", "orca-bot", "--bot", session]) == 0
    register()
    return register


def orca_json(capsys, *argv):
    capsys.readouterr()
    assert ding.main(list(argv)) == 0
    return json.loads(capsys.readouterr().out)


@pytest.mark.parametrize("env, session", [("CLAUDE_CODE_HOST_SESSION_ID", CLAUDE_ID),
                                         ("ANTIGRAVITY_CONVERSATION_ID", AGY_ID)])
def test_orca_and_native_roles_exchange_signed_messages(orca_bot, env, session, monkeypatch, capsys, waiter):
    monkeypatch.delenv("ORCA_AGENT_SESSION_ID")
    monkeypatch.setenv(env, session)
    assert ding.main(["role", "take", "Designer"]) == 0
    assert ding.main(["send", "--role", "Verifier", "A"]) == 0
    sent = inbox.events(ding.sent_log())[-1]
    assert sent["outcome"] == "inbox_queued"
    key = sent["message_id"]
    assert orca_json(capsys, "delivery", key)["state"] == "queued"
    status = orca_json(capsys, "status", "--role", "Verifier")
    assert status["type"] == "unavailable" and status["pending"] == 1
    waiter(session)
    monkeypatch.setenv("ORCA_AGENT_SESSION_ID", "bot")
    monkeypatch.setenv("CODEX_THREAD_ID", THREAD_ID)
    assert inbox.current_session() is None
    claim = orca_json(capsys, "inbox", "--role", "Verifier", "--claim")
    message, = claim["messages"]
    assert (message["id"], message["text"], message["sender"]) == (key, "[from Designer]\nA", "Designer")
    assert orca_json(capsys, "inbox", "--role", "Verifier", "--claim") == {"messages": [], "batch_id": None}
    assert orca_json(capsys, "delivery", key)["state"] == "claimed"
    assert orca_json(capsys, "inbox", "--resume", claim["batch_id"]) == claim
    assert ding.main(["send", "--role", "Design", "B: A"]) == 0
    reply, = inbox.take(session)
    assert reply["text"] == "[from Verifier]\nB: A"
    for _ in range(2):
        assert ding.main(["inbox", "--ack", claim["batch_id"]]) == 0
    assert orca_json(capsys, "delivery", key)["state"] == "acknowledged"
    assert ding.main(["inbox", "--resume", claim["batch_id"]]) == 1


def test_orca_native_codex_recipient_keeps_its_app_server_route(orca_bot, monkeypatch):
    monkeypatch.delenv("ORCA_AGENT_SESSION_ID")
    monkeypatch.setenv("CODEX_THREAD_ID", THREAD_ID)
    assert ding.main(["role", "take", "Design"]) == 0
    monkeypatch.setenv("ORCA_AGENT_SESSION_ID", "bot")
    sent = []
    monkeypatch.setattr(ding, "socket_for_thread", lambda thread, path: "fixture")

    def deliver(target, text, path, client, **modes):
        sent.append((target, text, path))
        return {"outcome": "started"}

    monkeypatch.setattr(ding, "deliver_message", deliver)
    assert ding.main(["send", "--role", "Designer", "reply"]) == 0
    assert sent == [(THREAD_ID, "[from Verifier]\nreply", "fixture")]


def test_orca_handoff_keeps_new_mail_and_quarantines_old_claims(orca_bot, monkeypatch, capsys):
    from dkitchen import config, roles

    address = roles.target("Verifier", config.load())
    orca_bot()
    assert roles.target("Verifier", config.load()) == address
    assert ding.main(["send", address, "first"]) == 0
    claim = orca_json(capsys, "inbox", "--role", "Verifier", "--claim")
    first = claim["messages"][0]["id"]
    assert ding.main(["send", address, "second"]) == 0
    orca_bot("replacement")
    assert ding.main(["send", address, "expired"]) == 1
    assert ding.main(["inbox", "--ack", claim["batch_id"]]) == 1
    assert orca_json(capsys, "delivery", first)["state"] == "needs_review"
    assert ding.main(["inbox", "--resume", claim["batch_id"]]) == 1
    assert orca_json(capsys, "status", "--role", "Verifier")["review_ids"] == [first]
    monkeypatch.setenv("ORCA_AGENT_SESSION_ID", "bot")
    assert ding.main(["inbox", "--role", "Verifier", "--claim"]) == 1
    orca_bot()
    assert ding.main(["inbox", "--ack", claim["batch_id"]]) == 1
    monkeypatch.delenv("ORCA_AGENT_SESSION_ID")
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", AGY_ID)
    capsys.readouterr()
    assert ding.main(["role", "take", "Verifier"]) == 0
    output = capsys.readouterr().out
    assert output.count("second") == 1 and "first" not in output and first in output
    orca_bot()
    assert orca_json(capsys, "inbox", "--role", "Verifier", "--claim")["messages"] == []


def test_orca_binds_each_claim_to_its_kitchen_role_and_chat(orca_bot, tmp_path, monkeypatch, capsys):
    assert ding.main(["send", "--role", "Verifier", "one"]) == 0
    batch = orca_json(capsys, "inbox", "--role", "Verifier", "--claim")["batch_id"]
    monkeypatch.setenv("ORCA_AGENT_SESSION_ID", "impostor")
    assert ding.main(["inbox", "--ack", batch]) == 1
    orca_bot(role="Designer")
    assert ding.main(["inbox", "--role", "Designer", "--ack", batch]) == 1
    (tmp_path / ".dkitchen.toml").write_text('repo = "example-isolated/fixture"\n')
    orca_bot()
    assert ding.main(["inbox", "--ack", batch]) == 1
    assert orca_json(capsys, "info", "--role", "Verifier")["generation"] == 1
    (tmp_path / ".dkitchen.toml").write_text('repo = "example/isolated-fixture"\n')
    assert ding.main(["inbox", "--ack", batch]) == 0


def test_orca_refuses_implicit_or_wrong_host_registration_and_unsupported_commands(orca_bot, monkeypatch):
    from dkitchen import orca

    monkeypatch.setenv("CODEX_THREAD_ID", THREAD_ID)
    assert ding.main(["role", "take", "Designer"]) == 1
    assert ding.main(["role", "take", "Designer", "--bot", "bot"]) == 1
    assert ding.main(["role", "take", "Designer", "--via", "orca-bot"]) == 1
    assert ding.main(["read", "--role", "Verifier"]) == 1
    assert ding.main(["watch", "--for", "Verifier"]) == 1
    assert ding.main(["inbox", "--role", "Verifier"]) == 1
    assert ding.main(["inbox", CLAUDE_ID, "--role", "Verifier", "--claim"]) == 1
    for mode in ("--interrupt", "--steer", "--supersede"):
        assert ding.main(["send", "--role", "Verifier", mode, "fail"]) == 1
    monkeypatch.setenv("ORCA_AGENT_SESSION_ID", "unknown")
    assert ding.main(["send", "--role", "Verifier", "unsigned"]) == 1
    monkeypatch.setattr(orca, "local_host", lambda: "other-host")
    assert ding.main(["role", "take", "Verifier", "--via", "orca-bot", "--bot", "unknown"]) == 1
    assert ding.main(["send", "--role", "Verifier", "--from", "Test", "fail"]) == 1


def test_orca_job_notification_follows_the_role_and_has_a_delivery_receipt(orca_bot, tmp_path, monkeypatch, capsys):
    def finish(command, env):
        orca_bot("other", "Designer")
        return 0, None

    monkeypatch.setattr(ding, "task_exit_code", finish)
    record = tmp_path / "job.jsonl"
    assert ding.main(["run", "--role", "Design", "--message", "done", "--record", str(record), "--", "true"]) == 0
    exit_event, notification = inbox.events(record)
    key = notification["client_message_id"]
    assert exit_event["thread_id"] == "claude:" + CLAUDE_ID
    assert notification["delivery_thread_id"].startswith("orca-bot:")
    assert orca_json(capsys, "delivery", key, "--record", str(record))["state"] == "queued"
    message, = orca_json(capsys, "inbox", "--role", "Design", "--claim")["messages"]
    assert message["text"] == "done" and message["id"] == key


def test_orca_handoff_during_identity_check_invalidates_the_claim(orca_bot, monkeypatch, capsys):
    from dkitchen import orca

    assert ding.main(["send", "--role", "Verifier", "queued"]) == 0
    with monkeypatch.context() as patch:
        patch.setattr(orca, "verify_current", lambda binding: orca_bot("other"))
        assert ding.main(["inbox", "--role", "Verifier", "--claim"]) == 1
    message, = orca_json(capsys, "inbox", "--role", "Verifier", "--claim")["messages"]
    assert message["text"].endswith("queued")


def test_orca_run_is_visible_without_reading_a_codex_thread(orca_bot, tmp_path, monkeypatch, capsys):
    from contextlib import nullcontext

    monkeypatch.setattr(ding, "task_exit_code", lambda command, env: (0, None))
    record = tmp_path / "bot-run.jsonl"
    assert ding.main(["run", "--role", "Verifier", "--message", "done", "--record", str(record), "--", "true"]) == 0
    run, = ding.registered_runs()
    assert run["thread_id"].startswith("orca-bot:")
    assert ding.run_state(run) == "exited(0)"
    monkeypatch.setattr(ding, "list_threads", lambda call: [])
    monkeypatch.setattr(ding, "app_server", lambda path: nullcontext(lambda *a: pytest.fail("Bot thread lookup")))
    monkeypatch.setattr(ding, "socket_path", lambda path: "fixture")
    capsys.readouterr()
    ding.show_board(None, all_threads=True, no_issue_lookup=True)
    assert run["thread_id"] in capsys.readouterr().out


def test_orca_lost_claim_output_can_be_recovered(orca_bot, monkeypatch, capsys):
    assert ding.main(["send", "--role", "Verifier", "retained"]) == 0
    with monkeypatch.context() as patch:
        def failed_output(*args):
            raise BrokenPipeError
        patch.setattr(sys.stdout, "write", failed_output)
        assert ding.main(["inbox", "--role", "Verifier", "--claim"]) == 1
    status = orca_json(capsys, "status", "--role", "Verifier")
    assert status["claimed"] == 1 and status["pending"] == 0
    batch, = status["batches"]
    recovered, = orca_json(capsys, "inbox", "--resume", batch)["messages"]
    assert recovered["text"].endswith("retained")


def test_orca_rechecks_automatic_signature_before_dispatch(orca_bot, monkeypatch):
    def handoff():
        orca_bot("replacement")
        return "sent too late"

    monkeypatch.setattr(sys, "stdin", SimpleNamespace(read=handoff))
    assert ding.main(["send", "--role", "Designer", "--message", "-"]) == 1
    assert not inbox.pending(CLAUDE_ID)


def test_orca_concurrent_claims_do_not_split_or_replay_mail(orca_bot):
    from concurrent.futures import ThreadPoolExecutor

    from dkitchen import config, roles

    for text in ("first", "second"):
        assert ding.main(["send", "--role", "Verifier", text]) == 0
    settings = config.load()
    barrier = threading.Barrier(2)

    def claim():
        barrier.wait(timeout=5)
        return roles.bot_inbox(settings, "Verifier", None, None)["messages"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [pool.submit(claim) for _ in range(2)]
        empty, claimed = sorted((f.result(timeout=10) for f in results), key=len)
    assert empty == []
    assert [m["text"] for m in claimed] == ["[from Verifier]\nfirst", "[from Verifier]\nsecond"]


def test_orca_interrupted_handoff_requires_review_without_replay(orca_bot, monkeypatch, capsys):
    from dkitchen import orca

    assert ding.main(["send", "--role", "Verifier", "transfer"]) == 0
    key = inbox.events(ding.sent_log())[-1]["message_id"]

    def interrupted(repo, batch):
        raise OSError("handoff interrupted")

    capsys.readouterr()
    with monkeypatch.context() as patch:
        patch.delenv("ORCA_AGENT_SESSION_ID")
        patch.setenv("ANTIGRAVITY_CONVERSATION_ID", AGY_ID)
        patch.setattr(orca, "handed_over", interrupted)
        assert ding.main(["role", "take", "Verifier"]) == 1
    assert key in capsys.readouterr().out
    assert not orca_json(capsys, "inbox", "--role", "Verifier", "--claim")["messages"]
    assert orca_json(capsys, "status", "--role", "Verifier")["review_ids"] == [key]
    receipt = orca_json(capsys, "delivery", key)
    assert receipt["state"] == "needs_review"
    batch = receipt["batch_id"]
    replay, = orca_json(capsys, "inbox", "--resume", batch)["messages"]
    assert replay["id"] == key
    assert ding.main(["inbox", "--ack", batch]) == 0
    assert orca_json(capsys, "delivery", key)["state"] == "acknowledged"


@pytest.mark.parametrize("failure", ["after_enqueue", "notification_record"])
def test_orca_run_recovers_delivery_after_partial_notification(orca_bot, tmp_path, monkeypatch, capsys, failure):
    from dkitchen import orca

    monkeypatch.delenv("ORCA_AGENT_SESSION_ID")
    monkeypatch.setenv("CODEX_THREAD_ID", THREAD_ID)
    assert ding.main(["role", "take", "Designer"]) == 0
    original, enqueue = ding.append_jsonl, orca.enqueue

    def finish(command, env):
        orca_bot("receiver", "Designer")
        return 0, None

    def append(path, event):
        if failure == "notification_record" and event.get("event") == "notification":
            raise OSError("log unavailable")
        original(path, event)

    def interrupt(event):
        enqueue(event)
        raise KeyboardInterrupt

    monkeypatch.setattr(ding, "task_exit_code", finish)
    monkeypatch.setattr(ding, "append_jsonl", append)
    if failure == "after_enqueue":
        monkeypatch.setattr(orca, "enqueue", interrupt)
    record = tmp_path / "notification.jsonl"
    assert ding.main(["run", "--role", "Designer", "--message", "done", "--record", str(record), "--", "true"]) == 0
    key = inbox.events(record)[0]["client_message_id"]
    assert orca_json(capsys, "delivery", key, "--record", str(record))["state"] == "queued"
    message, = orca_json(capsys, "inbox", "--role", "Design", "--claim")["messages"]
    assert message["id"] == key


def test_orca_status_rejects_a_handoff_during_the_probe(orca_bot, monkeypatch, capsys):
    from dkitchen import orca

    def takeover(binding):
        orca_bot("new")
        return True

    monkeypatch.setattr(orca, "available", takeover)
    assert ding.main(["status", "--role", "Verifier"]) == 1
    assert "changed hands" in capsys.readouterr().err


def test_orca_blocks_ambiguous_legacy_transfer_across_kitchens(tmp_path, monkeypatch, capsys):
    from dkitchen import orca, roles

    original = "example/isolated-fixture"
    other = "example-isolated/fixture"
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    settings = tmp_path / ".dkitchen.toml"
    settings.write_text(f'repo = "{other}"\n')
    ding.append_jsonl(roles.registry(original), {"role": "Designer", "kind": "claude", "id": CLAUDE_ID,
                                               "taken_at": "earlier", "generation": 7})
    path = inbox.paths(CLAUDE_ID)[0]
    ding.append_jsonl(path, {"event": "message", "id": "legacy", "text": "private"})
    monkeypatch.setattr(orca, "verify", lambda bot: orca.Binding(orca.local_host(), bot, "home"))
    take = ["role", "take", "Designer", "--via", "orca-bot", "--bot", "bot"]
    assert ding.main(take) == 1 and "private" not in capsys.readouterr().out
    settings.write_text(f'repo = "{original}"\n')
    monkeypatch.setenv("CLAUDE_CODE_HOST_SESSION_ID", CLAUDE_ID)
    assert ding.main(["role", "take", "Designer"]) == 0
    settings.write_text(f'repo = "{other}"\n')
    assert ding.main(take) == 0 and "private" not in capsys.readouterr().out
    assert roles.holder("Designer", other)["generation"] == 1
    assert roles.holder("Designer", original)["generation"] == 7
    assert CLAUDE_ID in roles.all_holder_ids()
    assert inbox.take(CLAUDE_ID)[0]["text"] == "private"


def test_orca_automation_and_manual_run_share_one_external_attempt(orca_bot, capsys):
    from concurrent.futures import ThreadPoolExecutor

    from dkitchen import config, roles

    assert ding.main(["send", "--role", "Verifier", "external check"]) == 0
    claimed = orca_json(capsys, "inbox", "--role", "Verifier", "--claim", "--generation", "1")
    batch = claimed["batch_id"]
    message, = claimed["messages"]
    cfg = config.load()
    barrier = threading.Barrier(2)

    def attempt():
        barrier.wait(timeout=5)
        try:
            return roles.bot_inbox(cfg, None, None, None, review=batch)["state"]
        except ValueError:
            return "blocked"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [pool.submit(attempt) for _ in range(2)]
        assert sorted(f.result(timeout=10) for f in results) == ["blocked", "needs_review"]
    orca_bot()
    assert ding.main(["inbox", "--review", batch]) == 1
    assert ding.main(["inbox", "--ack", batch]) == 1
    assert ding.main(["inbox", "--ack", batch, "--receipt", " "]) == 1
    assert not orca_json(capsys, "inbox", "--role", "Verifier", "--claim")["messages"]
    assert orca_json(capsys, "inbox", "--resume", batch) == claimed
    status = orca_json(capsys, "status", "--role", "Verifier")
    assert status["review_ids"] == [message["id"]] and status["review_batches"] == [batch]
    assert orca_json(capsys, "delivery", message["id"])["state"] == "needs_review"
    assert ding.main(["inbox", "--ack", batch, "--receipt", "ticket#42"]) == 0
    assert ding.main(["inbox", "--ack", batch, "--receipt", "ticket#43"]) == 1
    receipt = orca_json(capsys, "delivery", message["id"])
    assert receipt["state"] == "acknowledged" and receipt["receipt"] == "ticket#42"


def test_orca_review_does_not_authorize_an_old_generation_or_a_new_holder(orca_bot, monkeypatch, capsys):
    assert ding.main(["send", "--role", "Verifier", "unconfirmed"]) == 0
    batch = orca_json(capsys, "inbox", "--role", "Verifier", "--claim")
    assert ding.main(["inbox", "--review", batch["batch_id"]]) == 0
    assert ding.main(["send", "--role", "Verifier", "still pending"]) == 0
    monkeypatch.delenv("ORCA_AGENT_SESSION_ID")
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", AGY_ID)
    capsys.readouterr()
    assert ding.main(["role", "take", "Verifier"]) == 0
    output = capsys.readouterr().out
    assert batch["messages"][0]["id"] in output and "still pending" in output and "unconfirmed" not in output
    orca_bot()
    assert ding.main(["inbox", "--ack", batch["batch_id"], "--receipt", "late"]) == 1
    assert ding.main(["inbox", "--resume", batch["batch_id"]]) == 1
    assert ding.main(["inbox", "--role", "Verifier", "--claim", "--generation", "1"]) == 1
    assert not orca_json(capsys, "inbox", "--role", "Verifier", "--claim", "--generation", "3")["messages"]


def test_orca_role_delivery_uses_watch_id_without_a_send_log(orca_bot, capsys):
    from dkitchen import config, roles, watch

    owner = roles.assignment("Verifier", config.load())
    path = watch.default_state(owner.repo, owner.role)
    path.parent.mkdir(parents=True)
    watch.BotWatch(owner).commit(path, {"since": watch.now(), "seen": {}, "stale": []}, ["watch event"])
    assert not ding.run_registry().with_name("sent.jsonl").exists()
    batch = orca_json(capsys, "inbox", "--role", "Verifier", "--claim")
    message, = batch["messages"]
    assert message["text"] == "watch event"
    assert orca_json(capsys, "delivery", message["id"])["state"] == "claimed"
    assert ding.main(["inbox", "--ack", batch["batch_id"]]) == 0
    assert orca_json(capsys, "delivery", message["id"])["state"] == "acknowledged"


def test_orca_alias_handoff_uses_the_existing_native_cursor(orca_bot):
    from dkitchen import config, watch

    cfg = config.load()
    options = SimpleNamespace(role="Design", state=None)
    name, canonical = watch.target(options, cfg, cfg.repo)
    assert name == "Designer" and canonical == watch.default_state(cfg.repo, "Designer")
    old = watch.default_state(cfg.repo, "Design")
    old.parent.mkdir(parents=True)
    old.write_text(json.dumps({"since": watch.now(), "seen": []}))
    assert watch.role_state(cfg, cfg.repo, "Designer") == old
    assert watch.target(options, cfg, cfg.repo) == (name, old)
    options.state = old.with_name("custom.json")
    assert watch.target(options, cfg, cfg.repo)[1] == options.state


@pytest.fixture
def orca_executor_cli(monkeypatch):
    from dkitchen import orca

    session, operation = "local-chat", "1700000000000-" + "a" * 32
    cwd = Path.cwd()
    tree = {"repoId": "repo", "id": f"repo::{cwd}", "path": str(cwd), "hostId": "local", "instanceId": "checkout",
            "isMainWorktree": False, "isArchived": False, "isBare": False}
    handle = f"structured-agent-session-{session}"
    launch = {"operationId": operation, "worktreeId": tree["id"],
              "outcome": {"kind": "structured", "sessionId": session, "tabId": handle, "handle": handle},
              "receipt": {"mode": "structured", "preferred": "structured", "reason": "requested"}}
    show = {"kind": "chat", "orcaSessionId": session, "places": []}
    place = {"kind": "chat", "orcaSessionId": session, "agent": "codex", "worktreeId": tree["id"],
             "hostId": "local", "state": "working", "paneKey": f"{handle}:pane"}
    caller = {"live": True, "orcaSessionId": f"orca_session_id:{session}"}
    receipt = {"v": 1, "kind": "chat", "orcaSessionId": session, "requestId": TRANSCRIPT_ID,
               "chat": {"sessionId": session, "operationId": "message-1"}, "delivery": "admitted_queued"}
    sent = {"status": "accepted", "receipt": receipt}
    wait = {"orcaSessionId": session, "requestId": TRANSCRIPT_ID, "status": "timed_out"}
    bots = []
    results = {"worktree": {"worktree": tree}, "bot": {"bots": bots}, "show": show, "launch": launch,
               "status": {"target": {"kind": "local"}, "runtime": {"reachable": True, "runtimeId": "runtime"},
                          "caller": caller},
               "send": sent, "wait": wait}
    calls, errors = [], {}

    def cli(argv, **kwargs):
        assert argv[0] == "orca" and argv[-3:] == ["--environment", "local", "--json"]
        assert kwargs["stdin"] == kwargs["stderr"] == subprocess.DEVNULL and kwargs["timeout"] > 0
        args = argv[1:-3]
        calls.append(args)
        action = args[1] if args[0] == "agent" else args[0]
        if action == "launch":
            assert kwargs["cwd"] == cwd and "--prompt" not in argv
        if action == "worktree":
            assert args == ["worktree", "show", "--worktree", f"path:{cwd}"]
        reply = {"ok": True, "_meta": {"runtimeId": "runtime"}, "result": results[action]}
        code = 2 if action == "wait" and wait["status"] == "timed_out" else 0
        if action in errors:
            reply = {"ok": False, "error": errors[action]}
            code = 1
        return subprocess.CompletedProcess(argv, code, json.dumps(reply))

    monkeypatch.setattr(subprocess, "run", cli)
    monkeypatch.setenv("ORCA_AGENT_SESSION_ID", session)
    monkeypatch.setenv("CODEX_THREAD_ID", THREAD_ID)
    binding = orca.executor_worktree(cwd)
    return SimpleNamespace(binding=binding, launch=launch, tree=tree, show=show, place=place, caller=caller, bots=bots,
                           sent=sent, wait=wait, calls=calls, errors=errors, operation=operation, session=session)


def test_orca_executor_blank_chat_claim_queue_and_wait_are_separate(orca_executor_cli):
    from dkitchen import orca

    f = orca_executor_cli
    f.binding.update(orca.launch_executor(f.binding))
    assert f.binding["operation_id"] == f.operation and f.binding["session_id"] == f.session
    assert orca.send_executor(f.binding, "first") == {"message_id": "message-1", "request_id": TRANSCRIPT_ID}
    assert f.calls[-1] == ["agent", "send", f.session, "--text", "first"]
    assert orca.wait_executor(f.binding, TRANSCRIPT_ID)["state"] == "timed_out"
    with pytest.raises(orca.ExecutorError):
        orca.executor_binding("example/kitchen", 42, THREAD_ID, f.binding)
    f.show["places"].append(f.place)
    row = orca.executor_binding("example/kitchen", 42, THREAD_ID, f.binding)
    path = orca.executor_path(THREAD_ID)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(row))
    assert orca.executor_address(THREAD_ID) == row
    orca.send_executor(row, "--now")
    assert f.calls[-1] == ["agent", "send", f.session, "--text=--now"]
    f.wait.update(status="done", outcome="success")
    assert orca.wait_executor(row, TRANSCRIPT_ID)["outcome"] == "success"
    assert f.calls[-1] == ["agent", "wait", TRANSCRIPT_ID, "--timeout", "1"]
    f.show["places"].clear()
    with pytest.raises(orca.ExecutorError, match="read-only"):
        orca.send_executor(row, "refuse missing place")
    assert sum(call[:2] == ["agent", "send"] for call in f.calls) == 2


@pytest.mark.parametrize("change", [{"isMainWorktree": True}, {"hostId": "remote"}, {"instanceId": "other"},
                                    {"isBare": True}, {"isArchived": True}, {"id": "folder::/same/path::workspace:1"}])
def test_orca_executor_rechecks_the_managed_checkout_before_launch(orca_executor_cli, change):
    from dkitchen import orca

    f = orca_executor_cli
    f.tree.update(change)
    with pytest.raises(orca.ExecutorError):
        orca.launch_executor(f.binding)
    assert all(args[0] == "worktree" for args in f.calls)


@pytest.mark.parametrize("fault", ["terminal", "worktree", "prompt", "handle", "operation", "busy", "wrong place"])
def test_orca_executor_refuses_unverified_blank_chat(orca_executor_cli, fault):
    from dkitchen import orca

    f = orca_executor_cli
    if fault == "terminal":
        f.launch["outcome"]["kind"] = "terminal"
    elif fault == "worktree":
        f.launch["worktreeId"] = "another"
    elif fault == "prompt":
        f.launch["prompt"] = {"outcome": "sent"}
    elif fault == "handle":
        f.launch["outcome"]["handle"] = "another"
    elif fault == "operation":
        f.launch["operationId"] = None
    else:
        f.show["places"].append(f.place)
        if fault == "wrong place":
            f.place.update(worktreeId="another", state="done")
    with pytest.raises(orca.ExecutorError) as exc:
        orca.launch_executor(f.binding)
    assert not exc.value.retryable and all(args[:2] != ["agent", "send"] for args in f.calls)


@pytest.mark.parametrize("fault", ["bot", "caller", "thread", "env", "moved", "agent", "cleared"])
def test_orca_executor_claim_requires_an_independent_matching_caller(orca_executor_cli, monkeypatch, fault):
    from dkitchen import orca

    f = orca_executor_cli
    f.binding.update(orca.launch_executor(f.binding))
    f.show["places"].append(f.place)
    if fault == "bot":
        f.bots.append({"self": True})
    elif fault == "caller":
        f.caller.update(orcaSessionId="orca_session_id:other")
    elif fault == "env":
        monkeypatch.setenv("ORCA_AGENT_SESSION_ID", "wrong")
    elif fault == "thread":
        monkeypatch.setenv("CODEX_THREAD_ID", TRANSCRIPT_ID)
    elif fault == "moved":
        monkeypatch.chdir(Path.cwd().parent)
    elif fault == "cleared":
        f.place.update(paneKey="structured-agent-session-other:pane")
    else:
        f.place.update(agent="agy")
    with pytest.raises(orca.ExecutorError):
        orca.executor_binding("example/kitchen", 42, THREAD_ID, f.binding)


def test_orca_executor_replays_only_a_known_launch_operation_and_never_resends(orca_executor_cli):
    from dkitchen import orca

    f = orca_executor_cli
    data = {"launchOutcome": "unknown", "launchRequest": {"prompt": "private"}}
    f.errors["launch"] = {"code": "agent_session_operation_unknown", "message": "private", "data": data}
    with pytest.raises(orca.ExecutorError) as exc:
        orca.launch_executor(f.binding)
    assert exc.value.operation_id is None and not exc.value.retryable and "private" not in str(exc.value)
    data["operationId"] = f.operation
    with pytest.raises(orca.ExecutorError) as exc:
        orca.launch_executor(f.binding)
    assert exc.value.retryable and exc.value.operation_id == f.operation
    f.errors.clear()
    f.binding.update(orca.launch_executor(f.binding, operation_id=exc.value.operation_id))
    launches = [args for args in f.calls if args[:2] == ["agent", "launch"]]
    assert launches[-1] == launches[-2] + ["--retry-launch", f.operation]
    f.errors["send"] = {"message": "private", "data": {"orchestrationRequestId": TRANSCRIPT_ID}}
    with pytest.raises(orca.ExecutorError) as exc:
        orca.send_executor(f.binding, "private")
    assert exc.value.request_id == TRANSCRIPT_ID and "private" not in str(exc.value)
    f.wait.update(status="done", outcome="success", requestId=THREAD_ID)
    with pytest.raises(orca.ExecutorError):
        orca.wait_executor(f.binding, exc.value.request_id)
    f.wait.update(requestId=TRANSCRIPT_ID, orcaSessionId="other")
    with pytest.raises(orca.ExecutorError):
        orca.wait_executor(f.binding, TRANSCRIPT_ID)
    assert sum(call[:2] == ["agent", "send"] for call in f.calls) == 1


@pytest.mark.parametrize("change", [
    {"kind": "terminal"}, {"orcaSessionId": "other"}, {"requestId": "--now"}, {"delivery": "unknown"},
    {"chat": {"sessionId": "other", "operationId": "message-1"}}, {"chat": {"sessionId": "local-chat"}},
])
def test_orca_executor_rejects_misaddressed_or_unidentified_send_receipts(orca_executor_cli, change):
    from dkitchen import orca

    f = orca_executor_cli
    f.binding.update(orca.launch_executor(f.binding))
    f.sent["receipt"].update(change)
    with pytest.raises(orca.ExecutorError) as exc:
        orca.send_executor(f.binding, "private text")
    assert "private text" not in str(exc.value)
    assert sum(call[:2] == ["agent", "send"] for call in f.calls) == 1
    assert not any(call[:2] == ["agent", "wait"] for call in f.calls)
