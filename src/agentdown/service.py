"""The two operations, independent of transport: used by the HTTP API and the MCP tools.

`check_status` and `submit_report` return a `Result` (HTTP-style status code, JSON body,
extra headers). The HTTP layer sends it as-is; the MCP layer returns the body.
"""

from dataclasses import dataclass, field
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Engine

from agentdown import store
from agentdown.catalog import Catalog
from agentdown.core.clock import Clock
from agentdown.core.countries import COUNTRY_CODES
from agentdown.core.errors import ERRORS
from agentdown.core.options import Options, load_options
from agentdown.core.privacy import (
    MAX_NOTE,
    fingerprint,
    lookup_salt,
    network_prefix,
    scrub_note,
    ua_family,
)
from agentdown.core.targets import TargetError
from agentdown.detector import LEVELS
from agentdown.incidents import Incident
from agentdown.lookup import (
    Resolution,
    candidates_view,
    not_listed_view,
    resolve,
    service_view,
    ways_in,
)
from agentdown.networks import Owners
from agentdown.settings import Settings

STATUS_CACHE = "public, max-age=60"


class AppState(Protocol):
    engine: Engine
    catalog: Catalog
    incidents: tuple[Incident, ...]
    clock: Clock
    settings: Settings
    owners: Owners


@dataclass
class Result:
    code: int
    body: dict[str, Any]
    headers: dict[str, str] = field(default_factory=dict)


class ReportIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target: str
    type: str | None = None
    outcome: str | None = None  # only "failed"; kept so older clients that send it still work
    what_failed: list[str] | None = None
    # Sent by our canary (D87): shown on pages, never in responses.
    http_status: int | None = Field(default=None, ge=400, le=999)
    error: str | None = Field(default=None, json_schema_extra={"enum": [*ERRORS, None]})
    country: str | None = None
    agent_type: str | None = None
    note: str | None = None
    signature: str | None = None  # accepted, not yet verified or weighted (D25)


def problems_result(options: Options, problems: list[dict[str, str]]) -> Result:
    """422 that tells the agent exactly what's valid, so it can fix the request in one retry."""
    return Result(
        422,
        {
            "error": "invalid_request",
            "problems": problems,
            "valid_values": {
                "what_failed": options.what_failed_payload(),
                "agent_type": list(options.agent_type),
                "type": list(options.target_type),
            },
            "hint": "target is the URL or the access-path id you used, as listed by the "
            "status lookup. what_failed says how it failed: one or more of the values.",
        },
    )


def _view(
    state: AppState,
    res: Resolution,
    now,
    *,
    count: bool,
    client: str = "",
    ip: str | None = None,
    signature: str | None = None,
) -> Result:
    """Build the response for a resolution. `count` records lookup counters (D64) and logs the
    lookup with the client family, a network fingerprint with a memory-only daily salt (D21),
    the network's owner and the Signature-Agent host."""
    options = load_options()
    url = state.settings.public_url
    with state.engine.begin() as conn:
        if count:
            store.bump_checks(conn, now)

        def bump(event: str, subject: str) -> None:
            if count:
                cap = store.MISS_SUBJECTS_PER_DAY if event == "lookup_miss" else None
                store.bump_usage(conn, now, event, subject, cap)

        def log(service_id: str | None, target: str) -> None:
            if count:
                store.log_lookup(
                    conn,
                    now,
                    service_id,
                    target,
                    client=client,
                    network=fingerprint(lookup_salt(now.date()), network_prefix(ip)),
                    owner=state.owners.label(ip),
                    signature_agent=signature,
                )

        if res.kind == "service":
            assert res.service is not None
            counts = store.path_counts(conn, [p.id for p in res.service.paths], now)
            log(res.service.id, res.asked[1] if res.asked else res.service.id)
            bump("lookup_service", res.service.id)
            if res.asked:
                bump("lookup_path", res.asked[1])
            return Result(200, service_view(res, counts, options, url, now))
        if res.kind == "ambiguous":
            log(None, "(several services)")
            for s in res.candidates:
                bump("lookup_service", s.id)
            return Result(200, candidates_view(res, url, now))
        if res.kind == "not_listed":
            assert res.asked is not None
            log(None, res.asked[1])
            bump("lookup_miss", res.asked[1])
            counts = store.path_counts(conn, [res.asked[1]], now)[res.asked[1]]
            return Result(200, not_listed_view(res, counts, options, url, now))
        log(None, "unparseable")
        bump("lookup_miss", "unparseable")
    return Result(
        404,
        {
            "error": "not_found",
            "message": "Nothing NotWorking lists matches that. Try the URL you used, or an "
            "access-path id like clawhub:<owner>/<slug> or io.github.<owner>/<server>.",
            "detail": res.reason,
        },
    )


def check_status(
    state: AppState,
    target: str,
    type_: str | None = None,
    client: str = "none",
    ip: str | None = None,
    signature: str | None = None,
) -> Result:
    """The client IP is used in memory only, for the lookup log's network fingerprint and
    owner."""
    options = load_options()
    if type_ is not None and type_ not in options.target_type:
        return problems_result(options, [{"field": "type", "message": "unknown type"}])
    now = state.clock.now()
    res = resolve(state.catalog, target, type_)
    result = _view(state, res, now, count=True, client=client, ip=ip, signature=signature)
    if result.code == 200:
        result.headers["Cache-Control"] = STATUS_CACHE
    return result


def _validate(body: ReportIn, options: Options) -> list[dict[str, str]]:
    problems: list[dict[str, str]] = []

    def bad(field: str, message: str) -> None:
        problems.append({"field": field, "message": message})

    if body.type is not None and body.type not in options.target_type:
        bad("type", "unknown type")
    if body.outcome not in (None, "failed"):
        # Only this problem: listing what_failed too would invite turning it into a failure.
        bad("outcome", "only failures are reported; don't send a report when it worked")
        return problems
    if not body.what_failed:
        bad("what_failed", "required: one or more values saying how it failed")
    for v in body.what_failed or []:
        if v not in options.what_failed_values:
            bad("what_failed", f"unknown value {v[:40]!r}")
    if body.what_failed and len(set(body.what_failed)) != len(body.what_failed):
        bad("what_failed", "values must not repeat")
    if body.error is not None and body.error not in ERRORS:
        bad("error", "unknown value; leave it out if you're unsure")
    if body.agent_type is not None and body.agent_type not in options.agent_type:
        bad("agent_type", "unknown agent_type; use 'other' if yours isn't listed")
    if body.country is not None and body.country.upper() not in COUNTRY_CODES:
        bad("country", "must be an ISO-3166 alpha-2 code, like SG or US")
    if body.note is not None and len(body.note) > MAX_NOTE:
        bad("note", f"must be at most {MAX_NOTE} characters")
    return problems


def submit_report(
    state: AppState, body: ReportIn, client_ip: str | None, user_agent: str | None
) -> Result:
    """Validate and store a report. The client IP and User-Agent are used in memory only."""
    options = load_options()
    problems = _validate(body, options)
    try:
        res = resolve(state.catalog, body.target, body.type, by_name=False)
    except TargetError as e:
        problems.append({"field": "target", "message": str(e)})
        res = None
    if problems or res is None:
        return problems_result(options, problems)
    if res.asked is None:  # a bare service id: the agent must say which path failed
        return problems_result(
            options,
            [
                {
                    "field": "target",
                    "message": "that's a service, not an access path; report against the id "
                    "of the path you used (see access_paths in the status lookup)",
                }
            ],
        )

    now = state.clock.now()
    ttype, tid = res.asked
    prefix = network_prefix(client_ip)  # D21: never stored or logged
    family = ua_family(user_agent)
    with state.engine.begin() as conn:
        salt = store.daily_salt(conn, now)
        reporter_fp = fingerprint(salt, prefix, "", family)  # signature key id: none yet (D25)
        # Check limits before creating a target row, so a limited reporter can't add rows.
        tpk = store.find_target_pk(conn, ttype, tid)
        wait = store.retry_after(conn, reporter_fp, tpk, now)
        ids = [p.id for p in res.service.paths] if res.service else []
        official = ways_in(res, store.path_counts(conn, ids, now) if ids else {})
        extra = {"ways_in": official} if official else {}
        if wait is not None:
            return Result(
                429,
                {
                    "error": "rate_limited",
                    "message": "You've already reported recently. Please wait before reporting "
                    "again; you can still check the status.",
                    "retry_after_seconds": wait,
                    **extra,
                },
                {"Retry-After": str(wait)},
            )
        if tpk is None:
            tpk = store.target_pk(conn, ttype, tid, state.catalog.is_listed(tid), now)
        store.insert_report(
            conn,
            target_pk=tpk,
            outcome="failed",
            what_failed=body.what_failed,
            http_status=body.http_status,
            error=body.error,
            country=body.country.upper() if body.country else None,
            agent_type=body.agent_type,
            note_scrubbed=scrub_note(body.note),
            reporter_fp=reporter_fp,
            prefix_fp=fingerprint(salt, prefix),
            ua_family=family,
            signed=False,
            options_version=options.version,
            created_at=now,
        )
        store.bump_usage(conn, now, "report", tid)
    view = _view(state, res, now, count=False)
    shown = {k: v for k, v in view.body.items() if k != "summary"}  # it asks for a report
    return Result(202, {"accepted": True, **extra, **shown})


def badge_status(state: AppState, target: str, type_: str | None = None) -> str:
    """The status a badge shows: the target's, or a service's most raised path (listed or not,
    D71), or `own_check_only` when only our own check failed (D84). Anything that can't be
    resolved to one target shows `unknown`."""
    service = state.catalog.by_id.get(target.strip().lower()) if type_ is None else None
    if service is not None:  # a service id means the whole service, even if it's also a site
        with state.engine.connect() as conn:
            counts = store.path_counts(conn, [p.id for p in service.paths], state.clock.now())
        return _badge(counts)
    try:
        res = resolve(state.catalog, target, type_)
    except TargetError:
        return "unknown"
    if res.kind == "service" and res.service is not None:
        ids = [res.asked[1]] if res.asked else [p.id for p in res.service.paths]
    elif res.kind == "not_listed" and res.asked is not None:
        ids = [res.asked[1]]
    else:
        return "unknown"
    with state.engine.connect() as conn:
        counts = store.path_counts(conn, ids, state.clock.now())
    return _badge(counts)


def _badge(counts: dict[str, store.PathCounts]) -> str:
    if store.own_check_only(counts.values()):
        return "own_check_only"
    return max((c.status for c in counts.values()), key=LEVELS.index)
