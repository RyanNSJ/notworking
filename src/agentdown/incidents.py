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
FIELDS = {"date", "service", "title", "how", "who", "sector", "status", "sources"}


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
