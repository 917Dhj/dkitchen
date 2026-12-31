"""Deliver a handoff to one live Orca Dispatch and check it without resending."""
from __future__ import annotations

import os
import traceback
from collections.abc import Callable
from time import sleep

from dkitchen import orca

_SUBJECT = "dkitchen"


def report_wake_error(exc: Exception) -> str:
    """Keep the traceback local to the wrapper and the diagnostic on the job record."""
    traceback.print_exception(exc)
    return f"{type(exc).__name__}: {exc}"


class WakeUnverified(orca.HandoffNotSent):
    """Read-only checks failed before any delivery, possibly following a confirmed refusal."""

    def __init__(self, *, refused: bool, reason: str = "probe_exhausted"):
        if reason not in orca.WAKE_ALERTS:
            raise ValueError("Unknown Orca wake failure")
        self.reason = reason
        self.refused = refused
        detail = ("Orca runtime changed during verification" if reason == "runtime_changed"
                  else "Could not verify the Orca Worker after three retries")
        super().__init__(f"{detail}. No wake was delivered.")

    def notification(self) -> dict:
        result = {"outcome": "failed", "error": str(self), self.reason: True}
        if self.refused:
            return dict(result, wait_state="refused", refusal_code="recipient_busy")
        return dict(result, wait_state="not_sent")


def probe_wake(binding: dict, *, preflight: bool = False, refused: bool = False,
               permitted: Callable[[], bool] | None = None) -> None:
    """After any delay re-read the claim, even if the original Dispatch still looks live."""
    from dkitchen import ding

    for attempt, delay in enumerate((1, 2, 4, None)):
        try:
            if preflight and attempt == 0:
                orca.verify_executor(binding)
            else:
                current = ding.executor_route(binding["thread_id"])
                if current["runtime_id"] != binding["runtime_id"]:
                    raise orca.RuntimeChanged()
                if current != binding:
                    raise orca.ExecutorError("Orca executor changed during job")
            return
        except orca.RuntimeChanged:
            raise WakeUnverified(refused=refused, reason="runtime_changed") from None
        except orca.ProbeUnavailable:
            pass
        except OSError as exc:
            if not orca.transient_io(exc):
                raise
        if permitted is not None and not permitted():
            raise orca.HandoffNotSent("Orca wake permit revoked")
        if delay is None:
            break
        sleep(delay)
    raise WakeUnverified(refused=refused)


def _check(binding: dict, client_id: str) -> None:
    if (not orca._request_id(client_id) or binding.get("host") != orca.local_host()
            or not all(orca._identifier(binding.get(key)) for key in
                       ("runtime_id", "run_id", "dispatch_id", "session_id"))):
        raise orca.ExecutorError("Invalid local Orca worker address")


def _self(binding: dict) -> bool:
    chat, terminal = os.environ.get("ORCA_AGENT_SESSION_ID"), os.environ.get("ORCA_TERMINAL_HANDLE")
    return bool((chat and chat == binding.get("chat_id")) or (terminal and terminal == binding.get("session_id")))


def _sender(binding: dict) -> bool:
    return bool(os.environ.get("ORCA_AGENT_SESSION_ID") or os.environ.get("ORCA_TERMINAL_HANDLE")) and not _self(binding)


def _handoff(binding: dict, client_id: str) -> dict | None:
    result, _ = orca._metadata(
        "orchestration", "inbox", "--run", binding["run_id"], "--limit", "1000", "--full",
        runtime_id=binding["runtime_id"],
    )
    rows = [m for m in orca._rows(result, "messages") if m.get("thread_id") == client_id]
    if not rows:
        return None
    message = rows[0]
    recipients = (binding["session_id"], "dispatch:" + binding["dispatch_id"])
    if (len(rows) != 1 or message.get("type") != "handoff" or message.get("run_id") != binding["run_id"]
            or message.get("subject") != _SUBJECT or message.get("to_handle") not in recipients
            or not orca._identifier(message.get("id"))
            or type(message.get("read")) is not int or message["read"] not in (0, 1)):
        raise orca.ExecutorError("Cannot verify the Orca handoff", request_id=client_id)
    return message


def _preflight(binding: dict, client_id: str, *, here: bool, wake: bool,
               permitted: Callable[[], bool] | None = None) -> None:
    try:
        _check(binding, client_id)
        if binding.get("released") or binding.get("pending") or (here and not _sender(binding)):
            raise orca.ExecutorError("Orca handoff requires a separate sender and a live worker")
        if wake:
            probe_wake(binding, preflight=True, permitted=permitted)
            if here and not _sender(binding):
                raise orca.ExecutorError("Orca wake sender changed")
        else:
            orca.verify_executor(binding)
    except WakeUnverified:
        raise
    except orca.ExecutorError as exc:
        raise orca.HandoffNotSent(str(exc)) from None
    except (OSError, ValueError, RecursionError):
        raise orca.HandoffNotSent("Cannot verify the Orca handoff target") from None
    except Exception as exc:
        if not wake:
            raise
        raise orca.HandoffNotSent(report_wake_error(exc)) from None


def _submit(binding: dict, message: str, client_id: str, *, wake: bool, permitted: Callable[[], bool] | None) -> None:
    # Queueing can start a new Dispatch if the original settles between verify and send.
    delay = 2
    while True:
        try:
            orca._metadata(
                "orchestration", "send", "--to", "dispatch:" + binding["dispatch_id"], "--type", "handoff",
                "--delivery", "immediate", "--thread-id", client_id, "--subject", _SUBJECT,
                "--body-file", "-", "--full", runtime_id=binding["runtime_id"], input_text=message,
            )
            return
        except orca.HandoffRefused as exc:
            if not wake or not exc.transient:
                raise
            try:
                sleep(delay)
                probe_wake(binding, refused=True, permitted=permitted)
                same = _sender(binding)
                if permitted is not None:
                    same = same and permitted()
            except WakeUnverified:
                raise
            except (OSError, ValueError, KeyError, TypeError, RecursionError):
                same = False
            except Exception as error:  # noqa: BLE001 - preserve the confirmed refusal during rechecks
                report_wake_error(error)
                same = False
            if not same:
                raise
            delay = min(30, delay * 2)


def send_here(binding: dict, message: str, client_id: str, *, wake: bool = False,
              permitted: Callable[[], bool] | None = None) -> dict:
    _preflight(binding, client_id, here=True, wake=wake, permitted=permitted)
    if wake and permitted is not None and not permitted():
        raise orca.HandoffNotSent("Orca wake sender is no longer waiting")
    try:
        _submit(binding, message, client_id, wake=wake, permitted=permitted)
        row = _handoff(binding, client_id)
        if row and row.get("body") == message:
            return {"request_id": client_id, "message_id": row["id"]}
    except (orca.HandoffRefused, WakeUnverified):
        raise
    except (OSError, ValueError, RecursionError):
        pass
    raise orca.ExecutorError("Orca handoff unconfirmed. Check ding delivery before proceeding",
                             request_id=client_id) from None


def send_wake(binding: dict, message: str, client_id: str) -> dict:
    """Only job exits may wait for a busy turn on the original Dispatch."""
    # A foreground ding run cannot wait for its own turn to end. Detached launches clear the caller.
    return send(binding, message, client_id, wake=not _self(binding))


def send(binding: dict, message: str, client_id: str, *, wake: bool = False) -> dict:
    if _sender(binding):
        return send_here(binding, message, client_id, wake=wake)
    from dkitchen import orca_bridge

    _preflight(binding, client_id, here=False, wake=wake)
    try:
        receipt = orca_bridge.send(binding, message, client_id, wake=wake)
        if (isinstance(receipt, dict) and receipt.get("request_id") == client_id
                and orca._identifier(receipt.get("message_id"))):
            return {"request_id": client_id, "message_id": receipt["message_id"]}
    except (orca.HandoffRefused, orca.HandoffNotSent):
        raise
    except (OSError, ValueError, RecursionError):
        pass
    raise orca.ExecutorError("Orca bridge handoff unconfirmed. Check ding delivery before proceeding",
                             request_id=client_id) from None


def wait(binding: dict, client_id: str, *, message: str | None = None, message_id: str | None = None) -> dict:
    """Read is a delivery receipt only. Worker completion has its own worker_done check."""
    _check(binding, client_id)
    try:
        row = _handoff(binding, client_id)
    except (OSError, ValueError, RecursionError):
        raise orca.ExecutorError("Cannot verify the Orca handoff", request_id=client_id) from None
    if row and ((message is not None and row.get("body") != message)
                or (message_id is not None and row["id"] != message_id)):
        raise orca.ExecutorError("Orca handoff no longer matches the receipt", request_id=client_id)
    done = bool(row and row["read"])
    return {"request_id": client_id, "message_id": row["id"] if row else None,
            "state": "done" if done else "timed_out", "outcome": "success" if done else None}
