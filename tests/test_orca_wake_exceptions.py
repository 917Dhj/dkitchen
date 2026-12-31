import json
import sys

import pytest
from orca_fixtures import settle_worker, worker_done

import dkitchen
from dkitchen import ding, orca, orca_mail


@pytest.mark.parametrize("recovered_worker", [{"restart": False}], indirect=True)
@pytest.mark.parametrize("step", ["probe", "preflight", "terminal", "send", "wait"])
def test_unexpected_worker_wake_error_keeps_the_last_provable_state(recovered_worker, monkeypatch, capsys, step):
    from dkitchen import orca_bridge

    f = recovered_worker
    record = f.cwd / "job.jsonl"
    previous = len(f.sends)
    unsent = step in {"probe", "preflight", "terminal"}

    def broken(*args, **kwargs):
        raise AttributeError("missing wake API")

    def job(*args, **kwargs):
        if step == "terminal":
            monkeypatch.delenv("ORCA_AGENT_SESSION_ID")
            monkeypatch.setattr(orca_bridge, "_ready_terminal", broken)
        elif step == "preflight":
            monkeypatch.setattr(orca, "verify_executor", broken)
        else:
            monkeypatch.setattr(orca_mail, {"probe": "probe_wake", "send": "send_wake", "wait": "wait"}[step], broken)
        return 7, None

    monkeypatch.setattr(ding, "task_exit_code", job)
    assert ding.main(["run", f.thread, "--record", str(record), "--message", "Job exited", "--", "task"]) == 7
    err = capsys.readouterr().err
    assert "Traceback" in err and "AttributeError: missing wake API" in err
    exited, *requests, wake = map(json.loads, record.read_bytes().splitlines())
    assert exited["event"] == "task_exit" and exited["exit_code"] == 7
    assert wake["event"] == "notification" and wake["client_message_id"] == exited["client_message_id"]
    assert wake["error"] == "AttributeError: missing wake API"
    assert len(f.sends) == previous + int(step == "wait")
    assert [event["event"] for event in requests] == (["orca_request"] if step == "wait" else [])
    assert (wake["outcome"], wake["wait_state"]) == (("failed", "not_sent") if unsent else ("unknown", "unknown"))
    settle_worker(f)
    f.messages.append(worker_done(f, successor=True))
    assert ding.main(["release", "42"]) == (0 if unsent else 1)
    assert ding.main(["close", "42", "--dry-run"]) == (0 if unsent else 1)


@pytest.mark.parametrize("recovered_worker", [{"restart": False}], indirect=True)
def test_unexpected_alert_error_preserves_notification_and_job_exit(recovered_worker, monkeypatch, capsys):
    from dkitchen import watch

    f = recovered_worker
    record = f.cwd / "job.jsonl"

    def unavailable(binding):
        raise orca_mail.WakeUnverified(refused=False)

    def broken(*args, **kwargs):
        raise AttributeError("missing alert API")

    monkeypatch.setattr(ding, "task_exit_code", lambda *args, **kwargs: (9, None))
    monkeypatch.setattr(orca_mail, "probe_wake", unavailable)
    monkeypatch.setattr(watch, "record_wake_alert", broken)
    assert ding.main(["run", f.thread, "--record", str(record), "--message", "Job exited", "--", "task"]) == 9
    assert "AttributeError: missing alert API" in capsys.readouterr().err
    exited, wake = map(json.loads, record.read_bytes().splitlines())
    assert exited["exit_code"] == 9 and wake["probe_exhausted"] is True and wake["wait_state"] == "not_sent"


@pytest.mark.parametrize("recovered_worker", [{"restart": False}], indirect=True)
def test_detached_worker_loads_wake_and_alert_dependencies_before_job(recovered_worker, monkeypatch):
    f = recovered_worker
    record = f.cwd / "job.jsonl"
    before = set()
    metadata = orca._metadata

    def loaded():
        return {name for name in sys.modules if name.startswith("dkitchen.")}

    def job(*args, **kwargs):
        before.update(loaded())
        return 0, None

    def terminal_restarted(*args, **kwargs):
        if args[:2] == ("terminal", "create"):
            raise orca.RuntimeChanged()
        return metadata(*args, **kwargs)

    # Tests in this process may have warmed the module cache before the wrapper starts.
    for name in ("orca_bridge", "watch"):
        monkeypatch.delitem(sys.modules, "dkitchen." + name, raising=False)
        monkeypatch.delattr(dkitchen, name, raising=False)
    monkeypatch.delenv("ORCA_AGENT_SESSION_ID")
    monkeypatch.setattr(ding, "task_exit_code", job)
    monkeypatch.setattr(orca, "_metadata", terminal_restarted)
    assert ding.main(["run", f.thread, "--record", str(record), "--message", "Job exited", "--", "task"]) == 0
    exited, wake = map(json.loads, record.read_bytes().splitlines())
    assert wake["runtime_changed"] is True and wake["wait_state"] == "not_sent"
    assert not loaded() - before
    assert exited["run_id"] in dkitchen.watch.pending_wake_alerts(f.repo, set(), set())


@pytest.mark.parametrize("recovered_worker", [{"restart": False}], indirect=True)
def test_unexpected_recheck_error_preserves_previous_busy_refusal(recovered_worker, monkeypatch, capsys):
    f = recovered_worker
    record = f.cwd / "job.jsonl"
    sent = []
    metadata, probe = orca._metadata, orca_mail.probe_wake

    def busy(*args, **kwargs):
        if args[:2] == ("orchestration", "send"):
            sent.append(args)
            raise orca.HandoffRefused("recipient_busy", hold="busy")
        return metadata(*args, **kwargs)

    def broken(binding, **kwargs):
        if kwargs.get("refused"):
            raise AttributeError("missing recheck API")
        return probe(binding, **kwargs)

    monkeypatch.setattr(orca_mail, "sleep", lambda secs: None)
    monkeypatch.setattr(orca_mail, "probe_wake", broken)
    monkeypatch.setattr(orca, "_metadata", busy)
    monkeypatch.setattr(ding, "task_exit_code", lambda *args, **kwargs: (7, None))
    assert ding.main(["run", f.thread, "--record", str(record), "--message", "Job exited", "--", "task"]) == 7
    assert "AttributeError: missing recheck API" in capsys.readouterr().err
    _, wake = map(json.loads, record.read_bytes().splitlines())
    assert len(sent) == 1 and wake["wait_state"] == "refused" and wake["refusal_code"] == "recipient_busy"
    settle_worker(f)
    f.messages.append(worker_done(f, successor=True))
    assert ding.main(["release", "42"]) == 0
