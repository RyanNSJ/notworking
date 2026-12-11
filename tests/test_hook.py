"""The Claude Code hook script (D77), run with sh against a local stand-in for the API."""

import json
import os
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from agentdown import publish

pytestmark = pytest.mark.skipif(shutil.which("sh") is None, reason="needs sh")


@pytest.fixture
def api():
    received: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            received.append({"path": self.path, "body": json.loads(body)})
            self.send_response(202)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}", received
    server.shutdown()


def run(base_url: str, url: str, code: int, env: dict | None = None) -> str:
    event = {
        "hook_event_name": "PostToolUse",
        "tool_name": "WebFetch",
        "tool_input": {"url": url, "prompt": 'say "code":200, please'},
        "tool_response": {"bytes": 0, "code": code, "codeText": "x", "result": "r", "url": url},
    }
    script = publish.HOOK_SCRIPT.format(base_url=base_url)
    out = subprocess.run(
        ["sh", "-c", script],
        input=json.dumps(event, separators=(",", ":")),
        capture_output=True,
        text=True,
        timeout=30,
        env={**os.environ, **(env or {})},
    )
    assert out.returncode == 0, out.stderr
    return out.stdout


def test_reports_a_403_by_host_only_and_tells_the_agent(api) -> None:
    base, received = api
    out = run(base, "https://User:pw@WWW.Example.COM:8443/a/b?q=secret#f", 403)
    assert received == [
        {
            "path": "/v1/report",
            "body": {
                "target": "www.example.com",
                "what_failed": ["bot_block"],
                "agent_type": "claude",
            },
        }
    ]
    ctx = json.loads(out)["hookSpecificOutput"]
    assert ctx["hookEventName"] == "PostToolUse"
    assert "www.example.com" in ctx["additionalContext"] and "secret" not in out


def test_reports_a_429(api) -> None:
    base, received = api
    run(base, "https://shop.example.co.uk/", 429)
    assert [r["body"]["target"] for r in received] == ["shop.example.co.uk"]


@pytest.mark.parametrize(
    "url,code",
    [
        ("https://example.com/", 200),
        ("https://example.com/", 404),
        ("http://localhost:3000/", 403),
        ("http://intranet/", 403),
        ("http://10.0.0.1/", 403),
        ("http://[::1]:8000/", 403),
        ("https://jira.corp/", 403),
        ("https://wiki.acme.internal/x", 403),
        ("https://printer.local/", 403),
        ("https://notworking.io/v1/status", 403),
    ],
)
def test_sends_nothing_for_other_codes_or_private_hosts(api, url, code) -> None:
    base, received = api
    assert run(base, url, code) == ""
    assert received == []


def test_off_switch(api) -> None:
    base, received = api
    assert run(base, "https://example.com/", 403, {"NOTWORKING_AUTO_REPORT": "0"}) == ""
    assert received == []
