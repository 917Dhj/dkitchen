import socket
from contextlib import contextmanager
from uuid import uuid4

import pytest
import websocket
from orca_fixtures import settle_worker, worker_done

from dkitchen import ding
from dkitchen.ding import app_server


@pytest.mark.parametrize("recovered_worker", [{"restart": False}], indirect=True)
@pytest.mark.parametrize("command", [["release", "42"], ["close", "42", "--dry-run"]])
@pytest.mark.parametrize("servers, allowed", [
    (["notLoaded", 401], True),
    (["idle", 403], True),
    (["idle", 401, 403], True),
    (["idle", 401, "active"], False),
    (["missing", 403], False),
    (["notLoaded", 401, "timeout"], False),
    (["idle", "protocol"], False),
    (["idle", "misleading"], False),
    (["idle", 500], False),
    (["unknown", 401], False),
    (["notLoaded", "unknown", 401], False),
    (["idle", "unknown", 403], False),
    ([401, 403], False),
])
def test_orca_checks_each_codex_owner(recovered_worker, command, servers, allowed, monkeypatch, capsys):
    f = recovered_worker
    settle_worker(f)
    f.messages.append(worker_done(f, successor=True))
    if command[0] == "close":
        assert ding.main(["release", "42"]) == 0
    owners = [str(uuid4()), str(uuid4())]
    f.comments.extend({"body": f"Codex owner: {owner}"} for owner in owners)
    endpoints = {f"endpoint-{i}.sock": value for i, value in enumerate(servers)}
    monkeypatch.setattr(ding, "socket_candidates", lambda path: list(endpoints))

    @contextmanager
    def probe(path):
        value = endpoints[path]
        if isinstance(value, int):
            def reject(*args, **kwargs):
                raise websocket.WebSocketBadStatusException("denied", value, "denied")

            with socket.socket(socket.AF_UNIX) as local:
                local.bind(path)
                local.listen()
                monkeypatch.setattr(websocket, "create_connection", reject)
                with app_server(path):
                    pytest.fail("expected a denied handshake")
        if value == "timeout":
            raise TimeoutError()
        if value == "misleading":
            raise ValueError("401 Unauthorized")

        def call(method, params):
            assert method == "thread/list"
            if value == "protocol":
                return {}
            states = ["idle"] if value == "missing" else ["idle", value]
            return {"data": [{"id": owner, "cwd": str(f.cwd), "status": {"type": state}}
                             for owner, state in zip(owners, states)]}

        yield call

    monkeypatch.setattr(ding, "app_server", probe)
    capsys.readouterr()
    before = f.address.read_bytes()
    assert ding.main(command) == (0 if allowed else 1)
    output = capsys.readouterr()
    if allowed:
        for endpoint, value in endpoints.items():
            if isinstance(value, int):
                assert f"Skipped {endpoint}: WebSocket handshake returned {value}" in output.err
    else:
        assert "could not verify all Codex owners" in output.err or "still working" in output.err
        assert f.address.read_bytes() == before
        assert "would close" not in output.out
