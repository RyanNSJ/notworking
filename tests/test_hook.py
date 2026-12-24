"""The Claude Code hook script (D77), run with sh against a local stand-in for the API."""

import json
import os
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from agentdown import publish

# Set on a dev machine behind a proxy, and the hook stays quiet there.
NETWORK_VARS = (
    "HTTPS_PROXY",
    "https_proxy",
    "HTTP_PROXY",
    "http_proxy",
    "ALL_PROXY",
    "all_proxy",
    "NODE_EXTRA_CA_CERTS",
    "CLAUDE_CODE_REMOTE_ENVIRONMENT_TYPE",
)

pytestmark = pytest.mark.skipif(shutil.which("sh") is None, reason="needs sh")


WAYS = 'https://dev.example.com/api (route): Example\'s "Places" API. Needs a key \\ caf\u00e9.'


@pytest.fixture(params=[(202, {"accepted": True})])
def api(request):
    received: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            received.append({"path": self.path, "body": json.loads(body)})
            code, reply = self.server.reply  # type: ignore[attr-defined]
            self.send_response(code)
            self.end_headers()
            self.wfile.write(json.dumps(reply, separators=(",", ":"), ensure_ascii=False).encode())

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    server.reply = request.param  # type: ignore[attr-defined]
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
        env={k: v for k, v in os.environ.items() if k not in NETWORK_VARS} | (env or {}),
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


@pytest.mark.parametrize(
    "var,value",
    [
        ("HTTPS_PROXY", "http://proxy.acme.example:3128"),
        ("https_proxy", "http://proxy.acme.example:3128"),
        ("HTTP_PROXY", "http://proxy.acme.example:3128"),
        ("ALL_PROXY", "socks5://127.0.0.1:1080"),
        ("NODE_EXTRA_CA_CERTS", "/etc/ssl/acme-root.pem"),
    ],
)
def test_sends_nothing_when_the_403_may_come_from_the_users_own_network(api, var, value) -> None:
    base, received = api
    assert run(base, "https://example.com/", 403, {var: value}) == ""
    assert received == []


def test_an_empty_proxy_variable_is_no_proxy(api) -> None:
    base, received = api
    run(base, "https://example.com/", 403, {"HTTPS_PROXY": ""})
    assert len(received) == 1


def test_reports_from_an_anthropic_cloud_session_despite_its_proxy(api) -> None:
    base, received = api
    env = {
        "CLAUDE_CODE_REMOTE_ENVIRONMENT_TYPE": "cloud_default",
        "HTTPS_PROXY": "http://127.0.0.1:44137",
        "NO_PROXY": "127.0.0.1",
    }
    run(base, "https://example.com/", 403, env)
    assert len(received) == 1


def test_only_successful_fetches_reach_the_hook() -> None:
    # WebFetch raises on a block it recognises (EGRESS_BLOCKED), which fires PostToolUseFailure.
    assert list(publish.CLAUDE_HOOKS["hooks"]) == ["PostToolUse"]


@pytest.mark.parametrize(
    "api",
    [(202, {"accepted": True, "ways_in": WAYS, "z": "x"}), (429, {"ways_in": WAYS})],
    indirect=True,
)
def test_tells_the_agent_the_official_ways_in(api) -> None:
    base, _ = api
    out = run(base, "https://example.com/", 403)
    ctx = json.loads(out)["hookSpecificOutput"]["additionalContext"]
    assert WAYS in ctx and "The user decides" in ctx


def test_says_nothing_of_ways_in_when_there_are_none(api) -> None:
    base, _ = api
    assert "ways in" not in run(base, "https://example.com/", 403)


@pytest.mark.parametrize("api", [(500, {"ways_in": WAYS})], indirect=True)
def test_says_nothing_when_the_report_failed(api) -> None:
    base, _ = api
    assert run(base, "https://example.com/", 403) == ""
