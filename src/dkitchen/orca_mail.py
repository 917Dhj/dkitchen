"""Deliver a handoff to one live Orca Dispatch and check it without resending."""
from __future__ import annotations

import os

from dkitchen import orca

_SUBJECT = "dkitchen"


def _check(binding: dict, client_id: str) -> None:
    if (not orca._request_id(client_id) or binding.get("host") != orca.local_host()
            or not all(orca._identifier(binding.get(key)) for key in
                       ("runtime_id", "run_id", "dispatch_id", "session_id"))):
        raise orca.ExecutorError("Invalid local Orca worker address")


def _sender(binding: dict) -> bool:
    chat, terminal = os.environ.get("ORCA_AGENT_SESSION_ID"), os.environ.get("ORCA_TERMINAL_HANDLE")
    return bool(chat or terminal) and not (
        (chat and chat == binding.get("chat_id")) or terminal == binding["session_id"]
    )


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


def send_here(binding: dict, message: str, client_id: str) -> dict:
    _check(binding, client_id)
    if not _sender(binding) or binding.get("released") or binding.get("pending"):
        raise orca.ExecutorError("Orca handoff requires a separate sender and a live worker")
    orca.verify_executor(binding)
    # Queueing can start a new Dispatch if the original settles between verify and send.
    try:
        orca._metadata(
            "orchestration", "send", "--to", "dispatch:" + binding["dispatch_id"], "--type", "handoff",
            "--delivery", "immediate", "--thread-id", client_id, "--subject", _SUBJECT,
            "--body-file", "-", "--full", runtime_id=binding["runtime_id"], input_text=message,
        )
        row = _handoff(binding, client_id)
        if row and row.get("body") == message:
            return {"request_id": client_id, "message_id": row["id"]}
    except orca.HandoffRefused:
        raise
    except (OSError, ValueError, RecursionError):
        pass
    raise orca.ExecutorError("Orca handoff unconfirmed. Check ding delivery before proceeding",
                             request_id=client_id) from None


def send(binding: dict, message: str, client_id: str) -> dict:
    _check(binding, client_id)
    if _sender(binding):
        return send_here(binding, message, client_id)
    from dkitchen import orca_bridge

    if binding.get("released") or binding.get("pending"):
        raise orca.ExecutorError("This Orca worker is pending or released")
    orca.verify_executor(binding)
    try:
        receipt = orca_bridge.send(binding, message, client_id)
        if (isinstance(receipt, dict) and receipt.get("request_id") == client_id
                and orca._identifier(receipt.get("message_id"))):
            return {"request_id": client_id, "message_id": receipt["message_id"]}
    except orca.HandoffRefused:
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
