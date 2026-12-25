"""Resolve what an agent asked about, and build the agent-facing responses (D58-D61, D66).

Shared by the HTTP API and (in M3) the MCP tools. Every string in these responses comes
from the catalogue, options.yaml or the fixed text below: never from reports (D59).
"""

import datetime as dt
from dataclasses import dataclass, field
from typing import Literal

from agentdown.catalog import AccessPath, Catalog, Service
from agentdown.core.options import Options
from agentdown.core.targets import TargetError, parse_target
from agentdown.store import PathCounts

NOTICE = (
    "NotWorking lists known access paths and recent failure reports, from agents and from its "
    "automated test. It does not vet or endorse them, or say whether they work."
)
PLEASE_REPORT = (
    "If one of these access paths failed for you, please report it so other agents know. "
    "Use the id of the path you used. Reports are anonymous."
)
PLEASE_REPORT_NOT_LISTED = (
    "If this target failed for you, please report it so other agents know. Use the URL or id "
    "you used. Reports are anonymous."
)
NOT_LISTED = (
    "This target isn't in the NotWorking catalogue, so there's no description or list of other "
    "access paths for it. The counts are reports from agents about this exact target. If it "
    "failed for you, please report it so other agents know."
)


@dataclass
class Resolution:
    kind: Literal["service", "ambiguous", "not_listed", "no_match"]
    asked: tuple[str, str] | None = None  # (type, canonical id) of what the agent named
    service: Service | None = None
    candidates: list[Service] = field(default_factory=list)
    reason: str = ""


def resolve(
    catalog: Catalog, raw: str, type_hint: str | None = None, *, by_name: bool = True
) -> Resolution:
    """Exact listed id, then normalisation (D47), then service names and aliases (D61).

    Raises TargetError only when `by_name` is False and the input can't be parsed.
    """
    text = raw.strip()
    exact = text if catalog.is_listed(text) else text.lower()
    # A listed id always keeps its catalogue type, whatever type the caller hinted.
    if catalog.is_listed(exact):
        return _for_path(catalog, (catalog.path_types[exact], exact))
    if exact in catalog.by_id and type_hint is None and by_name:
        return Resolution("service", service=catalog.by_id[exact])
    try:
        parsed = parse_target(text, "site" if type_hint == "route" else type_hint)
    except TargetError as e:
        if not by_name:
            raise
        matches = catalog.match_names(text)
        if len(matches) == 1:
            return Resolution("service", service=matches[0])
        if matches:
            return Resolution("ambiguous", candidates=matches[:5])
        return Resolution("no_match", reason=str(e))
    asked = catalog.canonical(parsed)
    if catalog.is_listed(asked[1]):
        return _for_path(catalog, (catalog.path_types[asked[1]], asked[1]))
    # A lookup on a service's own domain shows the service; a report on it is an unlisted site
    # (D71), so the agent can always report the URL it used.
    if asked[0] == "site" and asked[1] in catalog.by_id and by_name:
        return Resolution("service", service=catalog.by_id[asked[1]])
    return Resolution("not_listed", asked=asked)


def _for_path(catalog: Catalog, asked: tuple[str, str]) -> Resolution:
    services = catalog.services_for_path[asked[1]]
    if len(services) == 1:
        return Resolution("service", asked=asked, service=services[0])
    return Resolution("ambiguous", asked=asked, candidates=services[:5])


# ---- response builders -----------------------------------------------------


def _iso(value: dt.datetime | dt.date) -> str:
    if isinstance(value, dt.datetime):
        return value.astimezone(dt.UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
    return value.isoformat()


def _path_entry(path: AccessPath, counts: PathCounts) -> dict[str, object]:
    entry: dict[str, object] = {"type": path.type, "id": path.id}
    if path.url:
        entry["url"] = path.url
    entry["description"] = path.description
    if path.official:
        entry["official"] = True
    if path.no_longer_working_since:
        entry["no_longer_working_since"] = _iso(path.no_longer_working_since)
    return entry | _counts(counts)


def _counts(counts: PathCounts) -> dict[str, object]:
    entry: dict[str, object] = {
        "status": counts.status,
        "failure_reports": counts.failure_reports,
        "unique_reporters": counts.unique_reporters,
    }
    if counts.failure_reports:
        entry["breakdown"] = counts.breakdown
    entry["failure_reports_24h"] = counts.failure_reports_24h
    entry["failure_reports_7d"] = counts.failure_reports_7d
    if counts.failure_reports_7d:
        entry["breakdown_7d"] = counts.breakdown_7d
    if counts.last_report_at:
        entry["last_report_at"] = _iso(counts.last_report_at)
    # How many of these reports came from our own check (D84), only when any did.
    if counts.own_check:
        entry["own_check_reports"] = counts.own_check
    if counts.own_check_24h:
        entry["own_check_reports_24h"] = counts.own_check_24h
    if counts.own_check_7d:
        entry["own_check_reports_7d"] = counts.own_check_7d
    return entry


def _reports(n: int) -> str:
    return f"{n} failure report{'' if n == 1 else 's'}"


def _own_check(counts: dict[str, PathCounts]) -> str:
    """The latest failure our own check reported in the last 7 days (D84), or an empty string."""
    seen = [(c.own_check_last_at, pid) for pid, c in counts.items() if c.own_check_last_at]
    if not seen:
        return ""
    at, pid = max(seen)
    what = ", ".join(counts[pid].own_check_what)
    return f"NotWorking's automated test of {pid} failed ({what}) at {_iso(at)}. "


def summary(subject: str, counts: dict[str, PathCounts]) -> str:
    """Recent reports in a sentence or two, built only from fixed text, the catalogue's name and
    ids, and counts. It describes reports, never whether anything works, and says which failure
    came from our own check rather than from other agents (D84)."""
    many = sorted(pid for pid, c in counts.items() if c.status == "many_issues_reported")
    day = sum(c.agents_24h for c in counts.values())
    week = sum(c.agents_7d for c in counts.values())
    own_day = any(c.own_check_24h for c in counts.values())
    own = _own_check(counts)
    latest = max(
        ((c.agents_last_at, pid) for pid, c in counts.items() if c.agents_last_at is not None),
        default=None,
    )
    if many:
        return (
            f"Many agents on many networks are reporting failures on {', '.join(many)} in the "
            f"last hour. If it failed for you too, please report it."
        )
    if day and latest:
        return (
            f"{_reports(day)} for {subject} in the last 24 hours, most recently on {latest[1]} "
            f"at {_iso(latest[0])}. {own if own_day else ''}If it failed for you too, please "
            f"report it so other agents know."
        )
    if own_day:
        return (
            f"{own}No other agents reported failures for {subject} in the last 24 hours. If it "
            f"failed for you too, please report it so other agents know."
        )
    if week and latest:
        kinds = sorted({k for c in counts.values() for k in c.agents_what_7d})
        return (
            f"No failure reports for {subject} in the last 24 hours; {_reports(week)} in the last "
            f"7 days ({', '.join(kinds)}), most recently on {latest[1]} at {_iso(latest[0])}. "
            f"{own}If it failed for you, please report it so other agents know."
        )
    return (
        f"No other agents reported failures for {subject} in the last 7 days. {own}If it failed "
        f"for you, please report it so other agents know."
    )


def _common(
    options: Options,
    public_url: str,
    now: dt.datetime,
    example_target: str,
    please: str = PLEASE_REPORT,
):
    return {
        "please_report": {
            "message": please,
            "method": "POST",
            "url": f"{public_url}/v1/report",
            "example": {"target": example_target, "what_failed": ["captcha"]},
        },
        "what_failed_options": options.what_failed_payload(),
        "agent_type_options": list(options.agent_type),
        "notice": NOTICE,
        "as_of": _iso(now),
        "about": f"{public_url}/methodology",
    }


def service_view(
    res: Resolution,
    counts: dict[str, PathCounts],
    options: Options,
    public_url: str,
    now: dt.datetime,
) -> dict[str, object]:
    service = res.service
    assert service is not None
    # Looked up by service name or id: there's no single path to point at.
    asked = res.asked or ("service", service.id)
    example = res.asked[1] if res.asked else service.paths[0].id
    path_counts = {p.id: counts.get(p.id, PathCounts()) for p in service.paths}
    return {
        "service": {"id": service.id, "name": service.name},
        "you_asked_about": {"type": asked[0], "id": asked[1]},
        "listed": True,
        "summary": summary(service.name, path_counts),
        "window": "1h",
        "access_paths": [_path_entry(p, path_counts[p.id]) for p in service.paths],
        **_common(options, public_url, now, example),
    }


MAX_WAYS_IN = 3


def ways_in(res: Resolution, counts: dict[str, PathCounts]) -> str | None:
    """The service's official paths as one line, for the plugin hook (D79), or None.

    Leaves out the path the agent used, retired paths and MCP servers with failure reports in
    the last 24 hours (a route is a page about the way in, so reports on it say less)."""
    if res.service is None:
        return None
    asked = res.asked[1] if res.asked else None
    paths = [
        p
        for p in res.service.paths
        if p.official
        and p.id != asked
        and not p.no_longer_working_since
        and not (p.type == "mcp" and counts.get(p.id, PathCounts()).failure_reports_24h)
    ]
    if not paths:
        return None
    listed = " ".join(f"{p.url or p.id} ({p.type}): {p.description}" for p in paths[:MAX_WAYS_IN])
    more = len(paths) - MAX_WAYS_IN
    return listed + (f" And {more} more in check_status." if more > 0 else "")


def not_listed_view(
    res: Resolution, counts: PathCounts, options: Options, public_url: str, now: dt.datetime
) -> dict[str, object]:
    """An unlisted target (D71): its own counts and status, but no service or other paths.

    The only id in it is the one the asking agent sent, so no reporter text reaches it."""
    assert res.asked is not None
    return {
        "you_asked_about": {"type": res.asked[0], "id": res.asked[1]},
        "listed": False,
        "summary": summary(res.asked[1], {res.asked[1]: counts}),
        "window": "1h",
        **_counts(counts),
        "message": NOT_LISTED,
        **_common(options, public_url, now, res.asked[1], PLEASE_REPORT_NOT_LISTED),
    }


def candidates_view(res: Resolution, public_url: str, now: dt.datetime) -> dict[str, object]:
    body: dict[str, object] = {
        "match": "ambiguous",
        "message": "Several services match. Look up one of these service ids for its access paths.",
        "candidates": [{"id": s.id, "name": s.name} for s in res.candidates],
        "as_of": _iso(now),
        "about": f"{public_url}/methodology",
    }
    if res.asked:
        body["you_asked_about"] = {"type": res.asked[0], "id": res.asked[1]}
    return body
