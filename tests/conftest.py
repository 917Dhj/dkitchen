import pytest


@pytest.fixture(autouse=True)
def outside_claude_code(monkeypatch):
    """Tests may run inside a Claude Code session; its identity must not leak into them."""
    for key in ("CLAUDE_CODE_HOST_SESSION_ID", "CLAUDE_CODE_SESSION_ID"):
        monkeypatch.delenv(key, raising=False)


@pytest.fixture(autouse=True)
def private_ding_state(tmp_path_factory, monkeypatch):
    """Inbox records and transcripts on the host running the tests must not show up in them."""
    root = tmp_path_factory.mktemp("host")
    monkeypatch.setenv("XDG_STATE_HOME", str(root / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(root / "config"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(root / "claude"))


@pytest.fixture(autouse=True)
def tickets_without_dependencies(monkeypatch):
    """No test reads a real ticket from GitHub; a test of the dependency line sets its own ticket body."""
    from dkitchen import ding
    monkeypatch.setattr(ding, "ticket_body", lambda repo, number: "")
