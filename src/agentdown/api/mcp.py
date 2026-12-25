"""MCP transport for the two operations (docs/design.md D34): tools `check_status` and `report`.

Streamable HTTP, stateless, JSON responses, served at /mcp on the same app. The tools call
the same `service` functions as the HTTP API, so behaviour and text are identical. All
descriptions are steward-written (fixed here, or generated from options.yaml).
"""

from typing import Annotated, Any, Literal

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import Field
from starlette.applications import Starlette

from agentdown import __version__, publish, service
from agentdown.core.options import load_options
from agentdown.core.privacy import signature_agent
from agentdown.service import AppState, ReportIn

INSTRUCTIONS = (
    "NotWorking is Downdetector for AI agents. When a site, URL route, MCP server or skill "
    "isn't working in a way that looks external (down or an outage, a timeout, a fetch "
    "that's blocked or errors, access denied, a 403 or 429, a Cloudflare challenge, a CAPTCHA, "
    "a login loop, an MCP server that won't connect, a tool or skill error), call "
    "check_status with the URL or id "
    "you used right away, before retrying or trying workarounds: it shows whether other "
    "agents are "
    "reporting the same problem, so you know whether to keep trying, and lists the service's "
    "other known access paths. Then "
    "call report with the id of the access path you used, so other agents know. Statuses "
    "describe recent failure reports, from agents and from NotWorking's automated test, not "
    "whether a path works. Never include personal data in a report."
)

CHECK_STATUS = (
    "Is it down or blocking agents for everyone, or just you? Use when a site, URL, MCP "
    "server or skill isn't working: down, unreachable or an outage, a timeout, blocked "
    "(access denied, 403, 429 rate limited, a Cloudflare 'Just a moment' challenge, a "
    "CAPTCHA), a login loop, an MCP server that won't connect or a tool that errors, or a "
    "skill that fails. "
    "Look up a service by the URL you used, an access-path id (clawhub:<owner>/<slug>, "
    "skills.sh:<owner>/<repo>/<skill>, an MCP Registry name like io.github.<owner>/<server>) "
    "or a service name. Returns a one-sentence summary, the service, every listed access path "
    "with a description and failure reports from the last hour (and the last 24 hours and 7 "
    "days as context), the what_failed values and how to report. The summary says so when a "
    "failure came from NotWorking's automated test and not from other agents. Unlisted "
    "targets return their own counts and status, with listed: false."
)


def _report_description() -> str:
    options = load_options()
    values = "; ".join(f"{o.value}: {o.description}" for o in options.what_failed)
    return (
        "Report that an access path failed for you. Use the access-path id from "
        "check_status, or the URL you used. Only report failures that came from the service, "
        "not ones caused by your own tools, permissions or settings (like a fetch tool that "
        "refuses a domain). Anonymous. Never include personal data, booking "
        "details, credentials or full URLs with query strings. target is which access path "
        "failed; what_failed is how, from this list (the same for every service): " + values
    )


def _client(ctx: Context) -> tuple[str | None, str | None]:
    """Client IP and User-Agent from the HTTP request, used in memory only (D21)."""
    request = getattr(ctx.request_context, "request", None)
    client = getattr(request, "client", None)
    headers = ctx.headers or {}
    return getattr(client, "host", None), headers.get("user-agent")


def build_mcp(state: AppState) -> tuple[MCPServer, Starlette]:
    options = load_options()
    TargetType = Literal[tuple(options.target_type)]  # pyright: ignore[reportInvalidTypeForm]
    WhatFailed = Literal[tuple(options.what_failed_values)]  # pyright: ignore[reportInvalidTypeForm]
    AgentType = Literal[tuple(options.agent_type)]  # pyright: ignore[reportInvalidTypeForm]

    server = MCPServer(
        "notworking",
        title="NotWorking",
        description=publish.REGISTRY_DESCRIPTION,
        instructions=INSTRUCTIONS,
        website_url=state.settings.public_url,
        version=__version__,
        log_level="WARNING",  # per-request INFO lines add noise; we never log client details
    )

    @server.tool(
        name="check_status",
        title="Is it down for everyone?",
        description=CHECK_STATUS,
        annotations=ToolAnnotations(
            title="Is it down for everyone?", read_only_hint=True, open_world_hint=False
        ),
    )
    def check_status(
        ctx: Context,
        target: Annotated[
            str, Field(description="The URL, access-path id or service name", max_length=2048)
        ],
        type: Annotated[  # noqa: A002 - matches the HTTP API parameter
            TargetType | None,  # pyright: ignore[reportInvalidTypeForm]
            Field(description="Optional, to disambiguate: site, route, mcp or skill"),
        ] = None,
    ) -> dict[str, Any]:
        ip, _ = _client(ctx)
        sig = signature_agent((ctx.headers or {}).get("signature-agent"))
        return service.check_status(state, target, type, "mcp", ip, sig).body

    @server.tool(
        name="report",
        title="Report an access path failure",
        description=_report_description(),
        annotations=ToolAnnotations(
            title="Report an access path failure",
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=False,
            open_world_hint=False,
        ),
    )
    def report(
        ctx: Context,
        target: Annotated[str, Field(description="The access-path id (or URL) you used")],
        what_failed: Annotated[
            list[WhatFailed],  # pyright: ignore[reportInvalidTypeForm]
            Field(description="How it failed: one or more values", min_length=1),
        ],
        type: Annotated[  # noqa: A002 - matches the HTTP API parameter
            TargetType | None,  # pyright: ignore[reportInvalidTypeForm]
            Field(
                description="Optional: site, route, mcp or skill. Use mcp for an MCP server "
                "that NotWorking doesn't list, since its name can look like a domain"
            ),
        ] = None,
        country: Annotated[
            str | None, Field(description="Optional ISO-3166 alpha-2 country code, like SG")
        ] = None,
        agent_type: Annotated[
            AgentType | None,  # pyright: ignore[reportInvalidTypeForm]
            Field(description="Optional: which agent you are; 'other' if not listed"),
        ] = None,
        note: Annotated[
            str | None,
            Field(
                description="Optional, at most 280 characters, no personal data. Never shown "
                "to other agents."
            ),
        ] = None,
    ) -> dict[str, Any]:
        body = ReportIn(
            target=target,
            type=type,
            what_failed=list(what_failed),
            country=country,
            agent_type=agent_type,
            note=note,
        )
        ip, user_agent = _client(ctx)
        return service.submit_report(state, body, ip, user_agent).body

    app = server.streamable_http_app(
        streamable_http_path="/mcp",
        json_response=True,
        stateless_http=True,
        # A public server behind Caddy: DNS-rebinding protection is for local servers.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    return server, app
