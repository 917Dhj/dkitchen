"""Opt-in integration checks against a local Codex binary and a loopback Responses stub."""

import json
import os
import shutil
import socketserver
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import pytest

from dkitchen import ding

pytestmark = pytest.mark.skipif(os.getenv("DKITCHEN_CODEX_COMPAT") != "1", reason="opt-in Codex integration")


def wait_for(check, timeout=15):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if result := check():
            return result
        time.sleep(0.05)
    pytest.fail(f"Timed out waiting for {check}")


class Responses(BaseHTTPRequestHandler):
    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        self.server.requests.append(self.path)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()

        def emit(kind, **data):
            event = json.dumps({"type": "response." + kind, **data})
            self.wfile.write(f"data: {event}\n\n".encode())

        try:
            emit("created", response={"id": "mock"})
            self.server.gate.wait(15)
            emit("output_item.done", item={"type": "message", "id": "msg", "role": "assistant",
                                          "phase": "final_answer", "content": [{"type": "output_text", "text": "ok"}]})
            emit("completed", response={"id": "mock", "status": "completed"})
        except (BrokenPipeError, ConnectionResetError):
            pass  # Steering can cancel an in-flight request.


class LocalCodex:
    def __init__(self, binary, root, model):
        self.binary = binary
        self.root = root
        self.model = model
        self.path = str(root / "server.sock")
        self.process = None

    def start(self):
        self.process = subprocess.Popen([self.binary, "app-server", "--listen", "unix://" + self.path],
                                       stdin=subprocess.DEVNULL)

        def ready():
            assert self.process.poll() is None
            return ding._socket_alive(Path(self.path))

        wait_for(ready)

    def stop(self):
        if self.process and self.process.poll() is None:
            self.process.terminate()
            self.process.wait(timeout=10)

    def turns(self):
        with ding.app_server(self.path) as call:
            return call("thread/turns/list", {"threadId": self.tid, "itemsView": "full",
                                               "sortDirection": "desc", "limit": 100})["data"]

    def idle(self):
        with ding.app_server(self.path) as call:
            return ding.delivery_status(call, self.tid)["type"] == "idle"

    def send(self, text, **options):
        result = ding.deliver_message(self.tid, text, self.path, str(uuid4()), timeout=10, **options)
        assert result["error"] is None, result
        return result

    def launch(self, name, command):
        record = self.root / (name + ".jsonl")
        assert ding.main(["launch", name, "--socket", self.path, "--record", str(record),
                          "--message", name, "--", *command]) == 0
        return record

    def check_wake(self, record):
        def receipt():
            if record.exists():
                for line in record.read_text().splitlines(keepends=True):
                    if line.endswith("\n") and (event := json.loads(line))["event"] == "notification":
                        return event

        notification = wait_for(receipt)
        assert notification["outcome"] in {"started", "accepted", "queued_behind_active"}, notification
        mid = notification["client_message_id"]
        wait_for(lambda: ding.check_delivery(mid, record, self.path)["state"] == "completed")
        matches = [turn["id"] for turn in self.turns() for item in turn["items"] if item.get("clientId") == mid]
        assert len(matches) == 1
        wait_for(self.idle)


@pytest.fixture
def codex(monkeypatch):
    binary = shutil.which(os.environ.get("CODEX_BIN", "codex"))
    assert binary and shutil.which("tmux"), "Install Codex and tmux before running the compatibility checks"
    with TemporaryDirectory(prefix="dk-", dir="/tmp") as directory, monkeypatch.context() as m:
        root = Path(directory)
        binary = os.path.abspath(binary)
        m.chdir(root)
        for key in list(os.environ):
            if key not in {"PATH", "LANG"}:
                m.delenv(key)
        for key in ("HOME", "CODEX_HOME", "XDG_STATE_HOME", "TMUX_TMPDIR"):
            m.setenv(key, directory)
        m.setenv("PYTHONPATH", str(Path(ding.__file__).resolve().parents[1]))
        m.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
        m.setenv("NO_PROXY", "127.0.0.1")
        with ThreadingHTTPServer(("127.0.0.1", 0), Responses) as model:
            model.requests = []
            model.gate = threading.Event()
            model.gate.set()
            threading.Thread(target=model.serve_forever, daemon=True).start()
            (root / "config.toml").write_text(f"""model_provider = "stub"
model = "gpt-5.4"
[model_providers.stub]
name = "stub"
base_url = "http://127.0.0.1:{model.server_port}/v1"
wire_api = "responses"
request_max_retries = 0
stream_max_retries = 0
[analytics]
enabled = false
""")
            client = LocalCodex(binary, root, model)
            try:
                client.start()
                with ding.app_server(client.path) as call:
                    client.tid = call("thread/start", {"cwd": directory, "ephemeral": False})["thread"]["id"]
                    call("turn/start", {"threadId": client.tid, "input": [{"type": "text", "text": "seed"}]})
                    wait_for(lambda: model.requests and client.idle())
                m.setenv("CODEX_THREAD_ID", client.tid)
                assert model.requests == ["/v1/responses"]
                yield client
            finally:
                model.gate.set()
                client.stop()
                model.shutdown()
                # TMUX_TMPDIR is private and TMUX was cleared above.
                tmux_socket = root / f"tmux-{os.getuid()}" / "default"
                if tmux_socket.exists():
                    subprocess.run(["tmux", "-S", str(tmux_socket), "kill-server"], capture_output=True, check=False)


def test_busy_delivery(codex):
    codex.model.gate.clear()
    codex.send("busy")
    wait_for(lambda: len(codex.model.requests) == 2)
    queued = codex.send("obsolete")
    assert queued["outcome"] == "queued_behind_active"
    removed = ding.supersede_queued(codex.tid, codex.path, {queued["queued_submission_id"]: None})
    assert len(removed) == 1 and removed[0]["deleted"]
    assert codex.send("redirect", steer=True)["outcome"] == "steered"
    codex.send("next")
    codex.model.gate.set()
    wait_for(lambda: len(codex.turns()) == 3 and codex.idle())
    with ding.app_server(codex.path) as call:
        assert ding.read_reply(call, codex.tid) == "ok"


@pytest.mark.parametrize("restart", [False, True])
def test_detached_wake(codex, restart):
    release = codex.root / "release"
    record = codex.launch("wake", [sys.executable, "-c",
                                  "import os,time\nwhile not os.path.exists('release'): time.sleep(.05)"])
    if restart:
        codex.stop()
        codex.start()
    release.touch()
    codex.check_wake(record)


def test_desktop_peer(codex, monkeypatch):
    class Unauthorized(socketserver.BaseRequestHandler):
        def handle(self):
            if self.request.recv(4096):
                self.request.sendall(b"HTTP/1.1 401 Unauthorized\r\nContent-Length: 0\r\n\r\n")

    monkeypatch.setattr(ding, "SOCKET_DIRECTORY", codex.root)
    monkeypatch.setattr(ding, "daemon_socket", lambda: os.path.realpath(codex.path))
    with socketserver.UnixStreamServer(str(codex.root / "desktop-test.sock"), Unauthorized) as peer:
        threading.Thread(target=peer.serve_forever, daemon=True).start()
        try:
            assert ding.main(["status", codex.tid]) == 0
        finally:
            peer.shutdown()


# Stand in for GitHub only. The regular watch loop owns the state file and lock.
WATCH = """
import sys
from pathlib import Path
from dkitchen import config, ding, watch

def events(*args, **kwargs):
    Path("ready").touch()
    return [(watch.now(), line, True) for line in Path("batch").read_text().splitlines()] if Path("batch").exists() else []

config.load = lambda: config.Config(root=Path.cwd(), repo="local/test")
watch.collect = events
watch.pr_wakes = lambda *args: ([], {})
sys.exit(ding.main(["watch", "--for", "Designer", "--interval", "0.05", "--settle", "0", "--state", "watch.json"]))
"""


def test_watch_batches(codex):
    ready = codex.root / "ready"
    batch = codex.root / "batch"
    for index in range(24):
        concurrent = index % 4 == 1
        name = f"batch{index}"
        before = len(codex.model.requests)
        record = codex.launch(name, [sys.executable, "-c", WATCH])
        wait_for(ready.exists)
        time.sleep(0.25)
        assert not record.read_text() and len(codex.model.requests) == before
        if concurrent:
            codex.model.gate.clear()
            assert ding.main(["send", codex.tid, "--socket", codex.path, "--from", "peer",
                              "--message", f"direct-{index}"]) == 0
            wait_for(lambda before=before: len(codex.model.requests) > before)
        staging = batch.with_suffix(".tmp")
        staging.write_text(f"first-{index}\nsecond-{index}")
        staging.replace(batch)
        if concurrent:
            wait_for(lambda record=record: record.exists() and '"notification"' in record.read_text())
            codex.model.gate.set()
        codex.check_wake(record)
        assert len(codex.model.requests) == before + 1 + concurrent
        assert json.loads(record.read_text().splitlines()[0])["exit_code"] == 0
        log = next((codex.root / "ding/launch-records").glob(f"{name}-*.log"))
        output = log.read_text()
        assert "2 items" in output and f"first-{index}" in output and f"second-{index}" in output
        batch.unlink()
        ready.unlink()
    assert len(codex.turns()) == 1 + 24 + 6  # seed, batches, direct messages
