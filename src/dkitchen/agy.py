"""Antigravity (agy) executor support: ConversationService HTTP RPC and tmux CLI fallback.

When `ding` runs inside an Antigravity Desktop SSH session (`ANTIGRAVITY_LS_ADDRESS` and `ANTIGRAVITY_CSRF_TOKEN` are
set), it talks to the local language server's documented `product.v1.ConversationService` endpoint to create, inspect,
rename, and archive executor conversations right in the Desktop sidebar. Outside Antigravity (for example from a
Claude Code orchestrator), `launch_tmux()` starts an interactive `agy` CLI session in a dedicated tmux session so
unattended dispatch still works.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import urllib.error
import urllib.request
from uuid import uuid4

from dkitchen import inbox

SERVICE = "product.v1.ConversationService"
DEFAULT_TIMEOUT = 15
LOOKUP_TIMEOUT = 3  # a best-effort read, made per row by `ding board`, must not stall it on a stale endpoint


def endpoint(environ: dict | None = None) -> tuple[str, str] | None:
    """(address, csrf_token) for the local Antigravity ConversationService, or None outside Antigravity."""
    env = os.environ if environ is None else environ
    address = env.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    token = env.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    return (address, token) if address and token else None


def available(environ: dict | None = None) -> bool:
    return endpoint(environ) is not None


def _rpc(method: str, body: dict, *, environ: dict | None = None, timeout: float = DEFAULT_TIMEOUT) -> dict:
    found = endpoint(environ)
    if found is None:
        raise RuntimeError("Antigravity ConversationService is unavailable (ANTIGRAVITY_LS_ADDRESS or "
                           "ANTIGRAVITY_CSRF_TOKEN is not set)")
    address, token = found
    url = f"http://{address}/{SERVICE}/{method}"
    request = urllib.request.Request(
        url,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": token,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", errors="replace").strip()
        except OSError:
            pass
        raise RuntimeError(f"ConversationService/{method} HTTP {exc.code}: {detail or exc.reason}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeError(f"ConversationService/{method} failed: {exc}") from exc
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise RuntimeError(f"ConversationService/{method} returned invalid JSON") from exc
    if not isinstance(parsed, dict):
        raise RuntimeError(f"ConversationService/{method} returned unexpected payload")
    return parsed


def create_conversation(*, prompt: str, title: str | None = None, model: str | None = None,
                        project_id: str | None = None, tags: list[str] | None = None,
                        environ: dict | None = None) -> dict:
    """Create a Desktop conversation with an initial prompt and return the Conversation object."""
    env = os.environ if environ is None else environ
    body: dict[str, object] = {"prompt": [{"text": prompt}]}
    resolved_project = (project_id or env.get("ANTIGRAVITY_PROJECT_ID", "")).strip()
    if resolved_project:
        body["projectId"] = resolved_project
    if title and title.strip():
        body["title"] = title.strip()
    if model and model.strip():
        body["model"] = model.strip()
    if tags:
        body["tags"] = list(tags)
    reply = _rpc("CreateConversation", body, environ=env)
    conversation = reply.get("conversation")
    if not isinstance(conversation, dict) or not isinstance(conversation.get("id"), str) or not conversation["id"]:
        raise RuntimeError("ConversationService/CreateConversation returned no conversation id")
    return conversation


def get_conversation(conversation_id: str, *, environ: dict | None = None) -> dict | None:
    """Best-effort metadata and runState for one conversation; None when unavailable or unreadable."""
    if not available(environ):
        return None
    try:
        return _rpc("GetConversation", {"conversationId": inbox.bare(conversation_id)}, environ=environ,
                    timeout=LOOKUP_TIMEOUT)
    except RuntimeError:
        return None


def rename_conversation(conversation_id: str, title: str, *, environ: dict | None = None) -> dict:
    """Update a Desktop conversation's custom title."""
    return _rpc("UpdateConversation", {
        "conversationId": inbox.bare(conversation_id),
        "annotations": {"title": title},
    }, environ=environ)


def archive_conversation(conversation_id: str, *, environ: dict | None = None) -> dict:
    """Archive a Desktop conversation so finished executors leave the sidebar."""
    return _rpc("UpdateConversation", {
        "conversationId": inbox.bare(conversation_id),
        "annotations": {"archived": True},
    }, environ=environ)


def conversation_title(conversation: dict | None) -> str | None:
    if not isinstance(conversation, dict):
        return None
    annotations = conversation.get("annotations")
    title = annotations.get("title") if isinstance(annotations, dict) else None
    return title.strip() if isinstance(title, str) and title.strip() else None


def conversation_archived(conversation: dict | None) -> bool:
    if not isinstance(conversation, dict):
        return False
    annotations = conversation.get("annotations")
    return bool(annotations.get("archived")) if isinstance(annotations, dict) else False


def conversation_run_state(conversation: dict | None) -> str | None:
    if not isinstance(conversation, dict):
        return None
    state = conversation.get("state")
    value = state.get("runState") if isinstance(state, dict) else None
    return value if isinstance(value, str) and value else None


def _tmux_slug(name: str | None) -> str:
    slug = re.sub(r"[^A-Za-z0-9_-]+", "-", (name or "").strip()).strip("-_")[:24]
    return slug or "session"


def _unique_tmux_name(tmux: str, base: str) -> str:
    probe = subprocess.run([tmux, "has-session", "-t", base], capture_output=True, text=True, timeout=5, check=False)
    if probe.returncode != 0:
        return base
    return f"{base}-{uuid4().hex[:6]}"


def launch_tmux(*, cwd: Path, message: str, issue: int | None = None, name: str | None = None,
                model: str | None = None, project: str | None = None, add_dirs: tuple[Path, ...] = (),
                state_root: Path | None = None) -> str:
    """Start an interactive `agy` CLI session in a dedicated tmux session with the initial prompt; its name.

    The prompt goes through a private file, which the runner deletes once it has read it.
    """
    tmux = shutil.which("tmux")
    if tmux is None:
        raise ValueError("tmux executable not found in PATH; install tmux or pass --print")
    agy_bin = shutil.which("agy")
    if agy_bin is None:
        raise ValueError("agy executable not found in PATH; install agy CLI or pass --print")
    base_state = state_root or (Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "ding")
    prompts_dir = (base_state / "launch-records").resolve()
    prompts_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    prompts_dir.chmod(0o700)
    base_name = f"ding-agy-issue{issue}" if issue is not None else f"ding-agy-{_tmux_slug(name)}-{uuid4().hex[:6]}"
    session_name = _unique_tmux_name(tmux, base_name)
    prompt_file = prompts_dir / f"{session_name}-{uuid4().hex[:8]}.prompt.txt"
    prompt_file.write_text(message, encoding="utf-8")
    prompt_file.chmod(0o600)

    # Unattended tmux executors run in fresh worktrees with nobody attached to answer trust or command prompts:
    # `--settings` trusts only this session's directories (never saved), and `--dangerously-skip-permissions`
    # keeps `ding claim`, `gh`, `ding launch`, and project tests from stalling on interactive approval.
    trusted = [str(cwd), *(str(extra) for extra in add_dirs)]
    settings_json = json.dumps({"trustedWorkspaces": trusted}, ensure_ascii=False)
    agy_argv = [agy_bin, "--mode", "auto", "--dangerously-skip-permissions", "--settings", settings_json]
    if model and model.strip():
        agy_argv += ["--model", model.strip()]
    if project and project.strip():
        agy_argv += ["--project", project.strip()]
    for extra in add_dirs:
        agy_argv += ["--add-dir", str(extra)]
    runner = (
        "unset CLAUDE_CODE_HOST_SESSION_ID CLAUDE_CODE_SESSION_ID CODEX_THREAD_ID "
        "ORCA_AGENT_SESSION_ID ORCA_STRUCTURED_SESSION "
        "ANTIGRAVITY_CONVERSATION_ID ANTIGRAVITY_LS_ADDRESS ANTIGRAVITY_CSRF_TOKEN ANTIGRAVITY_PROJECT_ID; "
        'prompt=$(cat "$1") && rm -f "$1" && shift && exec "$@" -i "$prompt"'
    )
    command = [tmux, "new-session", "-d", "-s", session_name, "-c", str(cwd), "--",
               "sh", "-c", runner, "ding-agy", str(prompt_file), *agy_argv]
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=30, check=False)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("tmux launch of agy timed out; inspect tmux before retrying") from exc
    if result.returncode:
        prompt_file.unlink(missing_ok=True)
        raise ValueError(f"tmux launch of agy failed: {result.stderr.strip() or result.returncode}")
    return session_name
