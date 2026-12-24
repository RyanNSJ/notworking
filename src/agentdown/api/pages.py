"""Human pages (M5, D42): the front page with the signal board, the service index, one page
per service, methodology and the dataset. Server-rendered Jinja2; charts are inline SVG.

Like the agent responses, every word on these pages comes from the catalogue, options.yaml,
the templates or fixed strings here. Report notes are never shown.
"""

import csv
import datetime as dt
import io
import json
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, Response
from fastapi.templating import Jinja2Templates
from markupsafe import Markup, escape

from agentdown import detector, publish, store
from agentdown.catalog import AccessPath, Service
from agentdown.detector import ISSUES, LEVELS, MANY, NONE
from agentdown.incidents import HOW, SECTORS, WHO
from agentdown.service import AppState
from agentdown.store import DAY_BUCKETS, DayActivity, PathCounts

router = APIRouter(include_in_schema=False)
templates = Jinja2Templates(directory=Path(__file__).parent.parent / "site" / "templates")
PAGE_CACHE = {"Cache-Control": "public, max-age=60"}
BOARD_SIZE = 10
RECENT_SIZE = 10
SEARCH_LIMIT = 50
LOOKUP_DAYS = 7
LOOKUPS_SHOWN = 100

# (name, description, files) for dataset search engines
DATASETS = [
    (
        "Services blocking or restricting AI agents",
        "News reports of websites and online services blocking or restricting AI bots and agents, "
        "with the date, service, how, who is affected, sector, status and source links.",
        ("incidents.csv",),
    ),
    (
        "Failure reports from AI agents",
        "Daily counts of failures reported for websites, MCP servers and skills by AI agents and "
        "by NotWorking's own check, by kind of failure, and every change of status with the "
        "numbers behind it.",
        ("daily.csv", "transitions.csv"),
    ),
]

STATUS_LABEL = {NONE: "no reported issues", ISSUES: "issues reported", MANY: "many issues reported"}
STATUS_CLASS = {NONE: "ok", ISSUES: "warn", MANY: "bad"}
OWN_CHECK_LABEL = "failed our check"  # issues reported, but only by our own check (D84)


def _label(status: str, counts: Sequence[PathCounts]) -> str:
    return OWN_CHECK_LABEL if store.own_check_only(counts) else STATUS_LABEL[status]


def _origin(total: int, own: int) -> str:
    """Where the reports of the last 24 hours came from, in a few words."""
    if not own:
        return f"{total} in 24h"
    if own == total:
        return "our own check" if total == 1 else f"our own check, {total} in 24h"
    return f"{total} in 24h, {own} from our own check"


@dataclass
class PathRow:
    path: AccessPath
    counts: PathCounts
    day: DayActivity

    @property
    def label(self) -> str:
        return _label(self.counts.status, [self.counts])

    @property
    def origin(self) -> str:
        return _origin(self.day.total, self.day.own_check)


@dataclass
class ServiceRow:
    service: Service
    paths: list[PathRow]
    status: str
    buckets: list[int]
    total_24h: int
    own_check_24h: int  # of the total, from our own check (D84)
    top_path: PathRow | None  # the path with the most reports in 24h, if any
    lookups_7d: int = 0
    lookups_today: int = 0  # status lookups today (UTC): context only, never a status

    @property
    def agents_24h(self) -> int:
        return self.total_24h - self.own_check_24h

    @property
    def own_check_only(self) -> bool:
        return store.own_check_only([r.counts for r in self.paths])

    @property
    def label(self) -> str:
        return _label(self.status, [r.counts for r in self.paths])

    @property
    def origin(self) -> str:
        return _origin(self.total_24h, self.own_check_24h)


def strip_svg(buckets: list[int], status: str, *, height: int, label: str) -> Markup:
    """A 24h bar strip: one bar per 15 minutes, in the status colour while raised."""
    width, top = 480, max(4, *buckets)
    bw = width / len(buckets)
    bars = []
    for i, v in enumerate(buckets):
        h = max(1.0, v / top * (height - 2))
        cls = "bar-hot" if v and status != NONE else "bar"
        bars.append(
            f'<rect class="{cls}" x="{i * bw + 0.5:.1f}" y="{height - h:.1f}" '
            f'width="{max(1.0, bw - 1):.1f}" height="{h:.1f}"/>'
        )
    return Markup(
        f'<svg class="strip" viewBox="0 0 {width} {height}" preserveAspectRatio="none" '
        f'role="img" aria-label="{escape(label)}">{"".join(bars)}</svg>'
    )


def _rows(
    state: AppState, now: dt.datetime, services: Sequence[Service] | None = None
) -> list[ServiceRow]:
    services = state.catalog.services if services is None else services
    ids = sorted({p.id for s in services for p in s.paths})
    with state.engine.connect() as conn:
        counts = store.path_counts(conn, ids, now)
        days = store.day_activity(conn, ids, now)
        checks = store.service_lookups(conn, now.date())
    rows = []
    for s in services:
        paths = [PathRow(p, counts[p.id], days[p.id]) for p in s.paths]
        status = max((r.counts.status for r in paths), key=LEVELS.index, default=NONE)
        buckets = [sum(r.day.buckets[i] for r in paths) for i in range(DAY_BUCKETS)]
        own = sum(r.day.own_check for r in paths)
        active = [r for r in paths if r.day.total]
        # The path most reported by agents, then the most reported at all.
        top = max(
            active,
            key=lambda r: (r.day.total - r.day.own_check, r.day.total, r.path.id),
            default=None,
        )
        rows.append(
            ServiceRow(
                s, paths, status, buckets, sum(buckets), own, top, lookups_today=checks.get(s.id, 0)
            )
        )
    return rows


def ranked(rows: list[ServiceRow]) -> list[ServiceRow]:
    """Raised statuses first (most reported by agents, then most reported at all), then the most
    looked-up services today (the count each row shows), then the last 7 days, then
    alphabetical. Access paths within a service stay alphabetical."""
    return sorted(
        rows,
        key=lambda r: (
            -LEVELS.index(r.status),
            -r.agents_24h if r.status != NONE else 0,
            -r.total_24h if r.status != NONE else 0,
            -r.lookups_today,
            -r.lookups_7d,
            r.service.name.lower(),
        ),
    )


def _counter(state: AppState) -> dict[str, tuple[int, int, int]]:
    """(lookups, reports from agents, failures of our own check) in the last 24 hours and the
    last 7 days, for the header."""
    now = state.clock.now()
    with state.engine.connect() as conn:
        return {
            "day": store.site_counts(conn, now, dt.timedelta(hours=24)),
            "week": store.site_counts(conn, now, dt.timedelta(days=7)),
        }


def _page(request: Request, name: str, **context: object) -> HTMLResponse:
    state: AppState = request.app.state
    return templates.TemplateResponse(
        request,
        name,
        {
            "public_url": state.settings.public_url,
            "repo_url": publish.REPO_URL,
            "cls": STATUS_CLASS,
            "strip": strip_svg,
            "site_description": publish.DESCRIPTION,
            "counter": _counter(state),
            **context,
        },
        headers=PAGE_CACHE,
    )


@router.api_route("/", methods=["GET", "HEAD"])
def home(request: Request) -> HTMLResponse:
    state: AppState = request.app.state
    now = state.clock.now()
    rows = _rows(state, now)
    with state.engine.connect() as conn:  # the last LOOKUP_DAYS days, today included
        lookups = store.service_lookups(conn, now.date() - dt.timedelta(days=LOOKUP_DAYS - 1))
    for r in rows:
        r.lookups_7d = lookups.get(r.service.id, 0)
    reported = [(r, p) for r in rows for p in r.paths if p.counts.failure_reports_24h]
    recent = sorted(reported, key=lambda rp: rp[1].counts.last_report_at or now, reverse=True)
    rows = ranked(rows)
    return _page(
        request,
        "home.html",
        board=rows[:BOARD_SIZE],
        recent=recent[:RECENT_SIZE],
        total_services=len(rows),
        install=publish.install_commands(state.settings.public_url),
        description=publish.DESCRIPTION,
    )


def matches(service: Service, q: str) -> bool:
    """Case-insensitive substring search over the name, id, aliases and access-path ids."""
    words = [service.name, service.id, *service.aliases, *(p.id for p in service.paths)]
    return any(q in w.lower() for w in words)


@router.api_route("/services", methods=["GET", "HEAD"])
def services(request: Request, q: str = "") -> HTMLResponse:
    """Search results and services with reports get charts, those reported by agents apart from
    those only our own check reported (D84); the rest are a compact A-Z list."""
    state: AppState = request.app.state
    q = " ".join(q.split())[:100]
    by_name = sorted(state.catalog.services, key=lambda s: s.name.lower())
    if q:
        found = [s for s in by_name if matches(s, q.lower())]
        rows = _rows(state, state.clock.now(), found[:SEARCH_LIMIT])
        return _page(request, "services.html", rows=rows, q=q, total=len(found), rest=[])
    rows = [r for r in _rows(state, state.clock.now(), by_name) if r.total_24h]
    reported = {r.service.id for r in rows}
    rest = [s for s in by_name if s.id not in reported]
    return _page(request, "services.html", rows=rows, q=q, total=len(by_name), rest=rest)


@router.api_route("/service/{service_id}", methods=["GET", "HEAD"])
def service_page(request: Request, service_id: str) -> HTMLResponse:
    state: AppState = request.app.state
    service = state.catalog.by_id.get(service_id)
    row = _rows(state, state.clock.now(), [service])[0] if service else None
    if row is None:
        response = _page(request, "not_found.html", asked=service_id)
        response.status_code = 404
        return response
    with state.engine.connect() as conn:
        week = store.daily_failures(
            conn, [p.path.id for p in row.paths], state.clock.now().date(), LOOKUP_DAYS
        )
    checks = [
        (p.counts.own_check_last_at, p.path.id, p)
        for p in row.paths
        if p.counts.own_check_last_at is not None
    ]
    news = [x for x in state.incidents if x.service == service_id]
    return _page(
        request,
        "service.html",
        row=row,
        week=week,
        last_check=max(checks, key=lambda x: x[:2], default=None),
        news=news,
        noindex=not _for_search(row.service, {x.service for x in news}),
        ways_in=[p for p in row.service.paths if p.official and not p.no_longer_working_since],
        hows=HOW,
        whos=WHO,
        day=_day,
        host=_host,
    )


def _for_search(service: Service, tracked: set[str]) -> bool:
    """Whether search engines should list the service's page (D82): only once it holds something
    of its own, a tracker entry, a second access path or an official one."""
    return service.id in tracked or not service.website_only


def _day(date: dt.date) -> str:
    return f"{date.day} {date:%b %Y}"


def _host(url: str) -> str:
    return (urlsplit(url).hostname or url).removeprefix("www.")


def stack_svg(months: list[tuple[dt.date, Counter[str]]], *, height: int = 100) -> Markup:
    """One column per month, stacked by sector in SECTORS order, a 2px gap between segments.
    Each column carries a native tooltip with its counts."""
    width, top = 480, max(3, *(sum(c.values()) for _, c in months))
    bw, unit = width / len(months), (height - 2) / top
    cols = []
    for i, (month, counts) in enumerate(months):
        x, y = i * bw + 1, float(height)
        segs = []
        for sector in SECTORS:
            if n := counts[sector]:
                h = n * unit
                segs.append(
                    f'<rect class="s-{sector}" x="{x:.1f}" y="{y - h + 2:.1f}" '
                    f'width="{max(1.0, bw - 2):.1f}" height="{max(1.0, h - 2):.1f}"/>'
                )
                y -= h
        total = sum(counts.values())
        detail = ", ".join(f"{s} {counts[s]}" for s in SECTORS if counts[s])
        tip = f"{month.strftime('%b %Y')}: {total} entr{'y' if total == 1 else 'ies'}"
        tip += f" ({detail})" if detail else ""
        cols.append(
            f'<g><title>{escape(tip)}</title><rect class="hit" x="{i * bw:.1f}" y="0" '
            f'width="{bw:.1f}" height="{height}"/>{"".join(segs)}</g>'
        )
    return Markup(
        f'<svg class="bars" viewBox="0 0 {width} {height}" preserveAspectRatio="none" '
        f'role="img" aria-label="Entries per month by sector; the table below lists them">'
        f"{''.join(cols)}</svg>"
    )


@router.api_route("/tracker", methods=["GET", "HEAD"])
def tracker(request: Request, how: str = "", who: str = "", sector: str = "") -> HTMLResponse:
    """News reports of services restricting AI bots or agents (D76), filtered by one label each."""
    state: AppState = request.app.state
    everything = state.incidents
    chosen = {
        "how": how if how in HOW else "",
        "who": who if who in WHO else "",
        "sector": sector if sector in SECTORS else "",
    }
    shown = [x for x in everything if all(v in ("", getattr(x, k)) for k, v in chosen.items())]
    months: list[tuple[dt.date, Counter[str]]] = []
    if everything:
        per_month: dict[dt.date, Counter[str]] = {}
        for x in shown:
            per_month.setdefault(x.date.replace(day=1), Counter())[x.sector] += 1
        month, last = everything[-1].date.replace(day=1), state.clock.now().date().replace(day=1)
        while month <= last:
            months.append((month, per_month.get(month, Counter())))
            month = (month + dt.timedelta(days=32)).replace(day=1)

    def link(**change: str) -> str:
        query = {k: v for k, v in (chosen | change).items() if v}
        return "/tracker" + (f"?{urlencode(query)}" if query else "")

    def count(key: str, value: str) -> int:
        return sum(getattr(x, key) == value for x in everything)

    return _page(
        request,
        "tracker.html",
        incidents=shown,
        total=len(everything),
        chart=stack_svg(months) if months else None,
        months=months,
        chosen=chosen,
        link=link,
        hows={k: (v, count("how", k)) for k, v in HOW.items()},
        whos={k: (v, count("who", k)) for k, v in WHO.items()},
        sectors={k: count("sector", k) for k in SECTORS},
        services=state.catalog.by_id,
        host=_host,
    )


@router.api_route("/tracker.xml", methods=["GET", "HEAD"])
def tracker_feed(request: Request) -> Response:
    """Atom feed of the tracker, newest first."""
    state: AppState = request.app.state
    url = state.settings.public_url
    entries = "".join(
        f"<entry><id>{escape(url)}/tracker#{escape(x.anchor)}</id>"
        f"<title>{escape(x.service)}: {escape(x.title)}</title>"
        f"<updated>{x.date.isoformat()}T00:00:00Z</updated>"
        f'<link href="{escape(url)}/tracker#{escape(x.anchor)}"/>'
        f"<summary>{escape(x.sector)}; {escape(HOW[x.how])}, {escape(WHO[x.who])}. Source: "
        f"{escape(', '.join(x.sources))}</summary></entry>"
        for x in state.incidents
    )
    updated = (state.incidents[0].date if state.incidents else state.clock.now().date()).isoformat()
    xml = (
        '<?xml version="1.0" encoding="utf-8"?><feed xmlns="http://www.w3.org/2005/Atom">'
        f"<id>{escape(url)}/tracker</id><title>NotWorking tracker: services blocking AI agents"
        f'</title><updated>{updated}T00:00:00Z</updated><link href="{escape(url)}/tracker"/>'
        f'<link rel="self" href="{escape(url)}/tracker.xml"/>'
        f"<author><name>NotWorking</name></author>{entries}</feed>"
    )
    return Response(
        xml, media_type="application/atom+xml", headers={"Cache-Control": "public, max-age=3600"}
    )


@router.api_route("/lookups", methods=["GET", "HEAD"])
def recent_lookups(request: Request) -> HTMLResponse:
    state: AppState = request.app.state
    with state.engine.connect() as conn:
        rows = store.recent_lookups(conn, LOOKUPS_SHOWN, listed_only=True)
    rows = [(store.utc(at), sid, target, client) for at, sid, target, client, *_ in rows]
    services = state.catalog.by_id
    return _page(request, "lookups.html", rows=rows, services=services, limit=LOOKUPS_SHOWN)


@router.api_route("/methodology", methods=["GET", "HEAD"])
def methodology(request: Request) -> HTMLResponse:
    return _page(request, "methodology.html", d=detector)


@router.api_route("/dataset", methods=["GET", "HEAD"])
def dataset(request: Request) -> HTMLResponse:
    url = request.app.state.settings.public_url
    datasets = [
        {
            "@context": "https://schema.org",
            "@type": "Dataset",
            "name": name,
            "description": description,
            "url": f"{url}/dataset",
            "license": "https://creativecommons.org/licenses/by/4.0/",
            "isAccessibleForFree": True,
            "creator": {"@type": "Organization", "name": "NotWorking", "url": f"{url}/"},
            "distribution": [
                {
                    "@type": "DataDownload",
                    "encodingFormat": "text/csv",
                    "contentUrl": f"{url}/dataset/{file}",
                }
                for file in files
            ],
        }
        for name, description, files in DATASETS
    ]
    return _page(request, "dataset.html", datasets=datasets)


@router.api_route("/privacy", methods=["GET", "HEAD"])
def privacy(request: Request) -> HTMLResponse:
    return _page(request, "privacy.html")


@router.api_route("/terms", methods=["GET", "HEAD"])
def terms(request: Request) -> HTMLResponse:
    return _page(request, "terms.html")


@router.api_route("/robots.txt", methods=["GET", "HEAD"])
def robots(request: Request) -> Response:
    """Crawl the pages, not the API: crawler lookups would inflate the lookup counts."""
    url = request.app.state.settings.public_url
    text = (
        f"User-agent: *\nAllow: /\nDisallow: /v1/\nDisallow: /mcp\n\nSitemap: {url}/sitemap.xml\n"
    )
    return Response(
        text, media_type="text/plain", headers={"Cache-Control": "public, max-age=3600"}
    )


@router.api_route("/sitemap.xml", methods=["GET", "HEAD"])
def sitemap(request: Request) -> Response:
    state: AppState = request.app.state
    url = state.settings.public_url
    pages = ["/", "/services", "/tracker", "/methodology", "/dataset", "/privacy", "/terms"]
    tracked = {x.service for x in state.incidents}
    pages += [f"/service/{s.id}" for s in state.catalog.services if _for_search(s, tracked)]
    body = "".join(f"<url><loc>{escape(url + p)}</loc></url>" for p in pages)
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{body}</urlset>'
    )
    return Response(
        xml, media_type="application/xml", headers={"Cache-Control": "public, max-age=3600"}
    )


def _csv(rows: list[list[object]], header: list[str], filename: str) -> Response:
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(header)
    writer.writerows(rows)
    return Response(
        buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={
            "Cache-Control": "public, max-age=3600",
            "Content-Disposition": f'inline; filename="{filename}"',
        },
    )


def _today(state: AppState) -> dt.datetime:
    now = state.clock.now()
    return dt.datetime.combine(now.date(), dt.time(), tzinfo=dt.UTC)


@router.api_route("/dataset/daily.csv", methods=["GET", "HEAD"])
def daily_csv(request: Request) -> Response:
    """One row per listed path per completed UTC day. Aggregates only (CC BY 4.0)."""
    state: AppState = request.app.state
    with state.engine.connect() as conn:
        reports = store.listed_reports(conn, _today(state))
    agg: dict[tuple[str, str, str], dict] = {}
    for ttype, tid, outcome, what_failed, fp, agent_type, created in reports:
        if outcome != "failed":  # older success reports, from before they were removed
            continue
        day = store.utc(created).date().isoformat()
        a = agg.setdefault(
            (day, ttype, tid), {"failed": 0, "own": 0, "reporters": set(), "what": {}}
        )
        a["failed"] += 1
        a["own"] += agent_type == store.OWN_CHECK
        a["reporters"].add(fp)  # fingerprints rotate daily, so this is per-day unique
        for w in what_failed or []:
            a["what"][w] = a["what"].get(w, 0) + 1
    rows = []
    for (day, ttype, tid), a in agg.items():
        services = ";".join(s.id for s in state.catalog.services_for_path.get(tid, []))
        what = ";".join(f"{k}={v}" for k, v in sorted(a["what"].items()))
        rows.append([day, services, ttype, tid, a["failed"], len(a["reporters"]), what, a["own"]])
    header = [
        "date", "service_ids", "path_type", "path_id", "failure_reports",
        "unique_failure_reporters", "what_failed", "own_check_reports",
    ]  # fmt: skip
    return _csv(rows, header, "notworking-daily.csv")


@router.api_route("/dataset/transitions.csv", methods=["GET", "HEAD"])
def transitions_csv(request: Request) -> Response:
    """Every status change on a listed path before today, with the detector's inputs."""
    state: AppState = request.app.state
    with state.engine.connect() as conn:
        transitions = store.listed_transitions(conn, _today(state))
    keys = [
        "n", "reports", "baseline", "p", "prefixes", "agent_types", "top_prefix_share",
        "reports_24h", "own_check_24h",
    ]  # fmt: skip
    rows = []
    for created, ttype, tid, old, new, inputs in transitions:
        data = inputs if isinstance(inputs, dict) else json.loads(inputs)
        when = store.utc(created).isoformat(timespec="seconds").replace("+00:00", "Z")
        rows.append([when, ttype, tid, old, new, *(data.get(k) for k in keys)])
    header = ["time", "path_type", "path_id", "from_status", "to_status", *keys]
    return _csv(rows, header, "notworking-transitions.csv")


@router.api_route("/dataset/incidents.csv", methods=["GET", "HEAD"])
def incidents_csv(request: Request) -> Response:
    """The tracker's entries, newest first (D76)."""
    state: AppState = request.app.state
    rows: list[list[object]] = [
        [
            x.date.isoformat(),
            x.service,
            x.title,
            x.how,
            x.who,
            x.sector,
            x.status,
            ";".join(x.sources),
        ]
        for x in state.incidents
    ]
    header = ["date", "service", "title", "how", "who", "sector", "status", "sources"]
    return _csv(rows, header, "notworking-incidents.csv")
