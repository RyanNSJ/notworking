"""The tracker (D76): news reports of services prohibiting or restricting AI bots' or agents'
access, including stated positions, liability shifts, support channels and regulator actions.

`catalog/incidents.yaml` is curated by stewards like the catalogue. Entries appear only on
the human pages and in the dataset, never in agent responses.
"""

import datetime as dt
from dataclasses import dataclass, replace
from pathlib import Path
from urllib.parse import urlsplit

import yaml

from agentdown.catalog import _SERVICE_ID, CatalogError

MAX_TITLE = 120
HOW = {
    "robots_txt": "robots.txt rule",
    "bot_wall": "bot wall",
    "captcha": "CAPTCHA",
    "login_wall": "login wall",
    "terms": "terms of service",
    "legal": "legal or regulatory action",
    "api": "API change",
    "statement": "public statement",
}
WHO = {
    "ai_crawlers": "AI crawlers",
    "ai_search": "AI search",
    "user_agents": "agents acting for users",
    "all_automation": "all automation",
}
SECTORS = ("shopping", "finance", "news", "travel", "social", "tech", "government")  # chart order
STATUSES = ("ongoing", "reversed")
# A finance entry's position on agents, strongest first: (group heading, label) on the banks page
# (D85). `other` entries stay off it.
STANCES = {
    "blocks": ("Say they block AI agents", "says it blocks"),
    "reported_block": ("Reported to block AI agents", "reported to block"),
    "bars": ("Don't allow AI agents", "doesn't allow"),
    "bars_logins": ("Bar sharing logins with AI agents", "bars sharing logins"),
    "limits": ("Limit AI agents, or are working on a block", "limits agents or plans a block"),
    "warns": (
        "Warn customers, or hold them responsible",
        "warns customers or holds them responsible",
    ),
    "calls": ("Refuse or limit phone calls from AI assistants", "limits calls"),
    "allows": ("Allow AI agents", "allows"),
}
FIRMS = {  # a finance service that isn't a bank
    "broker": "broker",
    "card": "card issuer",
    "payments": "payments app",
    "software": "runs banks' apps",
}
FIELDS = {
    "date", "service", "title", "how", "who", "sector", "stance", "starts", "firm", "status",
    "sources",
}  # fmt: skip


@dataclass(frozen=True)
class Incident:
    anchor: str  # date-service, unique on the page
    date: dt.date
    service: str  # the domain; links to the service page when it's a listed service id
    title: str
    how: str
    who: str
    sector: str
    status: str
    sources: tuple[str, ...]
    stance: str = ""  # finance only: one of STANCES, or "other"
    firm: str = ""  # finance only: one of FIRMS, empty for a bank
    starts: dt.date | None = None  # finance only: when new terms start, if after the report


def _fail(where: str, msg: str) -> CatalogError:
    return CatalogError(f"incidents: {where}: {msg}")


def _incident(i: int, raw: object) -> Incident:
    if not isinstance(raw, dict):
        raise _fail(f"entry {i}", "must be a mapping")
    service = raw.get("service")
    if not isinstance(service, str) or not _SERVICE_ID.match(service):
        raise _fail(f"entry {i}", f"bad service {service!r} (a domain like example.com)")
    where = f"entry {i} ({service})"
    if unknown := set(raw) - FIELDS:
        raise _fail(where, f"unknown fields: {', '.join(sorted(unknown))}")
    date = raw.get("date")
    if not isinstance(date, dt.date):
        raise _fail(where, "date must be a date like 2026-10-08")
    title = " ".join(str(raw.get("title") or "").split())
    if not title or len(title) > MAX_TITLE:
        raise _fail(where, f"needs a title of at most {MAX_TITLE} characters")
    for key, allowed in (("how", HOW), ("who", WHO), ("sector", SECTORS), ("status", STATUSES)):
        if raw.get(key) not in allowed:
            raise _fail(where, f"{key} must be one of {', '.join(allowed)}")
    stance, firm, starts = raw.get("stance"), raw.get("firm"), raw.get("starts")
    if raw["sector"] != "finance":
        if any(v is not None for v in (stance, firm, starts)):
            raise _fail(where, "stance, starts and firm are for finance entries only")
    elif stance not in (*STANCES, "other"):
        raise _fail(where, f"finance needs a stance, one of {', '.join(STANCES)} or other")
    elif firm is not None and firm not in FIRMS:
        raise _fail(where, f"firm must be one of {', '.join(FIRMS)}, or left out for a bank")
    elif starts is not None and (not isinstance(starts, dt.date) or starts <= date):
        raise _fail(where, "starts must be a date after the entry's own")
    sources = raw.get("sources")
    if (
        not isinstance(sources, list)
        or not sources
        or not all(isinstance(s, str) and urlsplit(s).scheme == "https" for s in sources)
    ):
        raise _fail(where, "sources must be a list of https:// URLs")
    return Incident(
        f"{date.isoformat()}-{service}",
        date,
        service,
        title,
        raw["how"],
        raw["who"],
        raw["sector"],
        raw["status"],
        tuple(sources),
        stance or "",
        firm or "",
        starts,
    )


def parse_incidents(text: str) -> tuple[Incident, ...]:
    """Newest first; anchors made unique with -2, -3 for a service's same-day entries."""
    raw = yaml.safe_load(text) or {}
    if not isinstance(raw, dict) or not isinstance(raw.get("incidents") or [], list):
        raise CatalogError("incidents: must be a mapping with an 'incidents' list")
    parsed = [_incident(i, r) for i, r in enumerate(raw.get("incidents") or [], 1)]
    parsed.sort(key=lambda x: (x.date, x.service), reverse=True)
    seen: dict[str, int] = {}
    out = []
    for x in parsed:
        n = seen[x.anchor] = seen.get(x.anchor, 0) + 1
        out.append(x if n == 1 else replace(x, anchor=f"{x.anchor}-{n}"))
    return tuple(out)


def load_incidents(path: str | Path) -> tuple[Incident, ...]:
    return parse_incidents(Path(path).read_text(encoding="utf-8"))
