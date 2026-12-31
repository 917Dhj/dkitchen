"""Pin a native job at registration and audit exceptions after a Worker hands back."""

from __future__ import annotations

import json
import re
import shlex
import time
from contextlib import ExitStack
from pathlib import Path

from dkitchen import ding, inbox, orca

UNRESOLVED = {"lost", "notify_unknown", "notify_failed"}


def _claim_path(thread: str) -> Path:
    key = ding.route_pin({"thread_id": thread})
    return ding.run_registry().parent / "native-claims" / f"{key}.json"


def note_claim(thread: str, repo: str, number: int) -> None:
    ding.save_dispatch(_claim_path(thread), {"thread_id": thread, "ticket": f"{repo}#{number}"})


def _read(path: Path) -> dict | None:
    if path.is_symlink():
        raise ValueError(f"Unexpected link in native job state: {path}")
    try:
        data = json.loads(path.read_bytes(), object_pairs_hook=orca._unique_fields)
    except FileNotFoundError:
        return None
    if not isinstance(data, dict) or not data:
        raise ValueError(f"Invalid native job state: {path}")
    return data


def _claim(thread: str) -> str | None:
    row = _read(_claim_path(thread))
    if row is None:
        return None
    if (row.get("thread_id") != thread or not isinstance(row.get("ticket"), str)
            or not re.fullmatch(rf"{ding.ISSUE_REPOSITORY}#[1-9][0-9]*", row["ticket"])):
        raise ValueError("Invalid native job claim")
    return row["ticket"]


def launch_pin(thread: str) -> str:
    return ding.route_pin({"thread_id": thread, "ticket": _claim(thread)})


def register_ticket(thread: str, explicit: str | None, pin: str | None, locks: ExitStack) -> str | None:
    """The launcher and tmux wrapper must agree even if this session claims a new ticket."""
    ticket = explicit or _claim(thread)
    if ticket:
        repo, number = ticket.split("#")
        locks.enter_context(ding.dispatch_lock(repo, int(number)))
    if (not explicit and ticket != _claim(thread)) or (pin is not None and pin != launch_pin(thread)):
        raise ValueError("Native job claim changed before launch. Check the ticket and retry")
    return ticket


def belongs_to(run: dict, ticket: str, owners: tuple[str, ...]) -> bool:
    thread = run["thread_id"]
    if (thread not in owners or run.get("worker_receipt") or thread.startswith((orca.CHAT_PREFIX, orca.PREFIX))
            or ding.is_orca_executor(thread)):
        return False
    if run.get("ticket"):
        return run["ticket"].lower() == ticket.lower()
    # Legacy sessions can own several tickets. Only an exclusive registered copy
    # provides additional evidence for a run without a ticket at launch.
    from dkitchen import copies
    cwd = Path(run["cwd"]).resolve()
    return {entry["ticket"].lower() for entry in copies.entries()
            if cwd.is_relative_to(Path(entry["path"]).resolve())} == {ticket.lower()}


def _path(repo: str, number: int) -> Path:
    key = ding.route_pin({"repo": repo.lower(), "ticket": number})
    return ding.run_registry().parent / "native-acknowledgements" / f"{key}.json"


def blocker(run: dict, number: int, state: str) -> str:
    detail = f"ticket job {state} {run['run_id']} (record: {run['record']}). "
    if inbox.is_target(run["thread_id"]):
        detail += "Read any pending job notification first. "
    elif state == "notify_unknown" and run.get("client_message_id"):
        detail += f"Check ding delivery {run['client_message_id']} --record {shlex.quote(run['record'])} first. "
    return (detail + "If the job has stopped, verify its result independently before using "
            f"ding release {number} --ack-job {run['run_id']} --reason TEXT")


def decisions(repo: str, number: int, worker: str) -> dict:
    data = _read(_path(repo, number))
    if data is None:
        return {}
    if (set(data) != {"ticket", "worker", "jobs"} or data["ticket"] != f"{repo.lower()}#{number}"
            or data["worker"] != worker or not isinstance(data["jobs"], dict)):
        raise ValueError("Mismatched native job acknowledgements")
    for key, job in data["jobs"].items():
        if (not orca._request_id(key) or not isinstance(job, dict) or job.get("run_id") != key
                or not isinstance(job.get("state"), str) or job["state"] not in UNRESOLVED
                or not isinstance(job.get("thread_id"), str) or not isinstance(job.get("evidence"), str)
                or not isinstance(job.get("reason"), str) or not job["reason"].strip()
                or type(job.get("timestamp_ns")) is not int or job["timestamp_ns"] <= 0
                or job.get("exit_code") is not None and type(job["exit_code"]) is not int):
            raise ValueError("Invalid native job acknowledgement")
    return data["jobs"]


def _evidence(run: dict, state: str, events: list[dict]) -> dict:
    exited = events[0] if events else {}
    client = run.get("client_message_id", exited.get("client_message_id"))
    wake = events[1] if len(events) == 2 else {}
    if (state not in UNRESOLVED or (state == "lost") != (not events) or len(events) > 2
            or events and (exited.get("event") != "task_exit" or type(exited.get("exit_code")) is not int
                           or not isinstance(exited.get("message"), str) or not orca._request_id(client))
            or wake and (wake.get("event") != "notification" or wake.get("message_id", client) != client)
            or any(e.get("client_message_id") != client or "orca_binding" in e or "role" in e
                   or "delivery_thread_id" in e for e in events)):
        raise ValueError(f"Cannot confirm native job {run['run_id']} ({state})")
    return {"run_id": run["run_id"], "thread_id": run["thread_id"], "state": state,
            "outcome": wake.get("outcome"), "exit_code": exited.get("exit_code"),
            "evidence": ding.route_pin({"run": run, "events": events})}


def acknowledged(run: dict, state: str, jobs: dict) -> bool:
    job = jobs.get(run["run_id"])
    if not job:
        return False
    events, _ = ding._job_evidence(run, strict=True)
    return job == dict(_evidence(run, state, events), reason=job["reason"], timestamp_ns=job["timestamp_ns"])


def _check_queue(run: dict, state: str, events: list[dict]) -> None:
    thread = run["thread_id"]
    exited = events[0] if events else {}
    client = run.get("client_message_id", exited.get("client_message_id"))
    if inbox.is_target(thread):
        if any(not client or item.get("id") == client for item in inbox.pending(thread)):
            raise ValueError(f"Read the pending inbox wake for job {run['run_id']} first")
    elif state != "notify_failed":
        delivery = ding.native_delivery_state(thread, client, exited.get("message"), None)
        if delivery.get("state") not in ("unknown", "failed", "interrupted", "completed"):
            raise ValueError(f"Cannot acknowledge a pending wake for job {run['run_id']}")


def propose(repo: str, number: int, worker: str, owners: list[str],
            requested: tuple[str, ...], reason: str) -> tuple[dict, list[dict]]:
    """Apply the operator's choices in memory until the entire ticket passes inspection."""
    jobs = decisions(repo, number, worker)
    runs = [run for run in ding.registered_runs(strict=True) if run["run_id"] in requested]
    if len(runs) != len(requested) or {run["run_id"] for run in runs} != set(requested):
        raise ValueError("Each --ack-job must name one registered run")
    for run in runs:
        key = run["run_id"]
        if not belongs_to(run, f"{repo}#{number}", tuple(owners)):
            raise ValueError(f"Job {key} is not a native job of this ticket")
        state = ding.run_state(run, strict=True)
        events, _ = ding._job_evidence(run, strict=True)
        evidence = _evidence(run, state, events)
        if key in jobs:
            if jobs[key] != dict(evidence, reason=reason, timestamp_ns=jobs[key]["timestamp_ns"]):
                raise ValueError(f"Job {key} differs from its recorded acknowledgement")
        else:
            jobs[key] = dict(evidence, reason=reason, timestamp_ns=time.time_ns())
    return jobs, runs


def verify_stopped(runs: list[dict], jobs: dict, locks: ExitStack) -> None:
    for run in runs:
        ding.lock_stopped_job(run, locks)
        job = jobs[run["run_id"]]
        events, _ = ding._job_evidence(run, strict=True)
        if _evidence(run, job["state"], events)["evidence"] != job["evidence"]:
            raise ValueError("Job changed during acknowledgement")
        _check_queue(run, job["state"], events)


def save(repo: str, number: int, worker: str, jobs: dict, requested: tuple[str, ...]) -> None:
    ding.save_dispatch(_path(repo, number), {"ticket": f"{repo.lower()}#{number}", "worker": worker, "jobs": jobs})
    for key in requested:
        job = jobs[key]
        code = job["exit_code"] if job["exit_code"] is not None else "unknown"
        print(f"Job {key}: exit {code}, wake {job['state']} ({job['outcome'] or 'unknown'}). "
              f"Acknowledged: {job['reason']}")
