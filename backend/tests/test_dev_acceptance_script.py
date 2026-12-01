"""通过回环假服务验证验收脚本的输出与写入守卫。"""

import json
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import urlsplit

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "dev_acceptance.py"
PROJECT = "/api/v1/projects/default"
CORRECTIONS = "/api/v1/corrections"
TOKEN = "test-bearer-from-fake-response"
PATCH = "仅用于检测泄漏的虚构补丁正文"
PENDING = "e11e1dab3a4b4976ae0525e5fe667b83"


@pytest.fixture
def api(tmp_path):
    requests = []
    configs = {
        f"{PROJECT}/discovery-config": {"lookback_days": 7},
        f"{PROJECT}/evolution/config": {"enabled": True},
    }
    proposals = [
        {
            "id": PENDING,
            "status": "pending",
            "source": "discovery",
            "target_kind": "override",
            "patch": PATCH,
            "structured_patch": {"tables": {"fictional.table": {"comment": PATCH}}},
        },
        {
            "id": "2325ee8c63c04795a679d5774a7ff2d13",
            "status": "rejected",
            "source": "discovery",
        },
        {
            "id": "5e2af6ef709e44e595e53f3dbb89676b",
            "status": "pending",
            "source": "evolution",
        },
    ]

    class Handler(BaseHTTPRequestHandler):
        def respond(self, status, data):
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(data).encode())

        def do_GET(self):
            path = urlsplit(self.path).path
            if path == CORRECTIONS:
                self.respond(200, proposals)
            elif path in configs:
                self.respond(200, configs[path])
            elif path.endswith("/discovery/runs/test-run"):
                self.respond(
                    200, {"id": "test-run", "status": "completed", "summary": TOKEN}
                )
            else:
                self.respond(404, {"detail": TOKEN})

        def record_write(self):
            path = urlsplit(self.path).path
            length = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(length)) if length else None
            requests.append((self.command, path, body))
            return path, body

        def do_PUT(self):
            path, body = self.record_write()
            configs[path] = body
            self.respond(200, body)

        def do_POST(self):
            path, _ = self.record_write()
            if path.endswith("/discovery/runs"):
                self.respond(
                    202, {"id": "test-run", "status": "running", "error": TOKEN}
                )
            else:
                self.respond(200, {"status": "rejected"})

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
        thread.start()

        def cli(*args):
            return subprocess.run(
                [sys.executable, "-I", str(SCRIPT), *args],
                env={
                    "HOME": str(tmp_path),
                    "DATAAGENT_TOKEN": TOKEN,
                    "DATAAGENT_BASE_URL": f"http://127.0.0.1:{server.server_port}",
                },
                check=False,
                capture_output=True,
                text=True,
                timeout=10,
            )

        try:
            yield cli, requests, configs
        finally:
            server.shutdown()
            thread.join()


def test_token_is_not_printed(api):
    cli, _, _ = api
    result = cli("run", "discovery")
    assert result.returncode == 0, result.stderr
    assert TOKEN not in result.stdout + result.stderr


@pytest.mark.parametrize("confirmed", [False, True])
def test_restore_requires_confirmation_and_replays_snapshot(api, tmp_path, confirmed):
    cli, requests, configs = api
    snapshot = tmp_path / "original.json"
    result = cli("snapshot", "--out", str(snapshot))
    assert result.returncode == 0, result.stderr
    original = json.loads(snapshot.read_text())
    configs[f"{PROJECT}/discovery-config"] = {"lookback_days": 90}
    configs[f"{PROJECT}/evolution/config"] = {"enabled": False}
    args = ["--yes"] if confirmed else []
    result = cli("restore", "--from", str(snapshot), *args)
    assert requests == (
        [
            ("PUT", f"{PROJECT}/discovery-config", original["discovery-config"]),
            ("PUT", f"{PROJECT}/evolution/config", original["evolution-config"]),
        ]
        if confirmed
        else []
    )
    assert (result.returncode == 0) == confirmed, result.stderr
    if confirmed:
        assert "lookback_days" in result.stderr
        assert "enabled" in result.stderr


@pytest.mark.parametrize("confirmed", [False, True])
def test_reject_requires_confirmation_and_checks_status_and_source(api, confirmed):
    cli, requests, _ = api
    args = ["--yes"] if confirmed else []
    result = cli("proposals", "--source", "discovery", "--reject-all-pending", *args)
    assert requests == (
        [("POST", f"{CORRECTIONS}/{PENDING}/reject", None)] if confirmed else []
    )
    assert (result.returncode == 0) == confirmed, result.stderr


def test_proposals_omits_patch(api):
    cli, _, _ = api
    result = cli("proposals")
    assert result.returncode == 0, result.stderr
    assert PENDING[:8] in result.stdout
    assert PATCH not in result.stdout + result.stderr
