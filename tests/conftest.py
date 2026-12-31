import os

import pytest

pytest_plugins = ["orca_fixtures"]


@pytest.fixture(autouse=True)
def outside_claude_code(monkeypatch):
    """Keep host session identities out of tests, including Orca chats running native clients."""
    for key in tuple(os.environ):
        if key.startswith("ORCA_"):
            monkeypatch.delenv(key)
    for key in ("CLAUDE_CODE_HOST_SESSION_ID", "CLAUDE_CODE_SESSION_ID",
                "ANTIGRAVITY_CONVERSATION_ID", "ANTIGRAVITY_LS_ADDRESS",
                "ANTIGRAVITY_CSRF_TOKEN", "ANTIGRAVITY_PROJECT_ID"):
        monkeypatch.delenv(key, raising=False)


@pytest.fixture(autouse=True)
def private_ding_state(tmp_path_factory, monkeypatch):
    """Inbox records and transcripts on the host running the tests must not show up in them."""
    root = tmp_path_factory.mktemp("host")
    monkeypatch.setenv("XDG_STATE_HOME", str(root / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(root / "config"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(root / "claude"))
    monkeypatch.setenv("ANTIGRAVITY_APP_DATA_DIR", str(root / "antigravity"))


@pytest.fixture(autouse=True)
def tickets_without_dependencies(monkeypatch):
    """No test reads a real ticket from GitHub; a test of the dependency line sets its own ticket body."""
    from dkitchen import ding
    monkeypatch.setattr(ding, "ticket_body", lambda repo, number: "")


@pytest.fixture(autouse=True)
def isolated_codex_daemon(monkeypatch, tmp_path):
    """Keep discovery inside the test even when run by a live Codex session."""
    from dkitchen import ding
    original = ding.daemon_socket
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.setattr(ding, "daemon_socket", lambda: None)
    monkeypatch.setattr(ding, "SOCKET_DIRECTORY", tmp_path / "sockets")
    return original
