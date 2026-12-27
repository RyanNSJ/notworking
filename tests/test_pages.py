"""Human pages, badge and dataset (M5)."""

import csv
import datetime as dt
import io
import json
import re
from collections.abc import Callable
from typing import Any, cast

import sqlalchemy as sa
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agentdown import jobs
from agentdown.api.v1 import BADGE, BADGE_LEFT
from agentdown.catalog import parse_catalog
from agentdown.core.clock import FixedClock
from agentdown.db.schema import checks_hourly
from agentdown.incidents import parse_incidents
from agentdown.service import AppState
from tests.conftest import PUBLIC_URL

FAIL = {"outcome": "failed", "what_failed": ["bot_block"]}


def spike(client_from: Callable[[str], TestClient], app: FastAPI, target: str, n: int = 5) -> None:
    for i in range(n):
        client_from(f"198.51.{100 + i}.1").post("/v1/report", json={"target": target, **FAIL})
    jobs.tick(cast(AppState, app.state))


def board_names(html: str) -> list[str]:
    return re.findall(r'class="row-name" href="/service/[^"]+">([^<]+)<', html)


def test_home_has_install_and_a_board(client: TestClient) -> None:
    r = client.get("/")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
    assert f"{PUBLIC_URL}/mcp" in r.text and "claude plugin install notworking" in r.text
    assert "Why install it" in r.text and 'a CAPTCHA or "are you human?" check' in r.text
    assert board_names(r.text) == ["Example Org", "Other Net", "XYZ Booking"]  # cold start: A-Z


def test_board_ranks_raised_then_looked_up(
    client: TestClient, client_from: Callable[[str], TestClient], app: FastAPI
) -> None:
    client_from("192.0.2.1").post("/v1/report", json={"target": "example.org", **FAIL})
    client.get("/v1/status", params={"target": "other.net"})  # a lookup, not a report
    spike(client_from, app, "xyz.com")
    html = client.get("/").text
    # Raised first, most reported first (one report raises Example Org); then by lookups.
    assert board_names(html) == ["XYZ Booking", "Example Org", "Other Net"]
    assert "xyz.com &middot; access blocked &middot; 5 in 24h" in html
    assert 'class="bar-hot"' in html  # reports are coloured while raised


def test_board_ranks_lookups_today_before_earlier_ones(
    client: TestClient, clock: FixedClock
) -> None:
    for _ in range(3):
        client.get("/v1/status", params={"target": "example.org"})
    clock.advance(dt.timedelta(days=2))
    client.get("/v1/status", params={"target": "xyz.com"})
    html = client.get("/").text
    # One lookup today outranks three earlier in the week; the 7 days break the tie.
    assert board_names(html) == ["XYZ Booking", "Example Org", "Other Net"]
    assert "1 lookup today" in html


def test_service_page(
    client: TestClient, client_from: Callable[[str], TestClient], app: FastAPI
) -> None:
    spike(client_from, app, "clawhub:abc/xyz-booking")
    r = client.get("/service/xyz.com")
    assert r.status_code == 200
    ids = re.findall(r'<div class="pid">(?:<a [^>]+>)?([^<]+?)(?:</a>)? <span', r.text)
    assert ids == sorted(ids) and len(ids) == 9  # alphabetical, every listed path
    assert "Agents have reported problems with XYZ Booking recently." in r.text
    assert "No longer working as of 2026-09-01." in r.text
    assert "/v1/badge?target=xyz.com" in r.text
    assert client.get("/service/nope.example").status_code == 404


def test_privacy_and_terms_pages(client: TestClient) -> None:
    privacy = client.get("/privacy")
    assert privacy.status_code == 200 and "IP addresses" in privacy.text
    assert client.get("/terms").status_code == 200
    assert 'href="/privacy"' in client.get("/").text  # linked from every page's footer


def test_methodology_numbers_come_from_the_detector(client: TestClient) -> None:
    text = client.get("/methodology").text
    assert "at least one failure report in the last 24 hours" in text
    assert "at least 15 distinct agents" in text and "1 in 1,000,000" in text
    assert "none over 30%" in text and "30 minutes" in text


def test_notes_never_appear_on_pages(client: TestClient) -> None:
    marker = "zebra-crossing-banana"
    client.post("/v1/report", json={"target": "xyz.com", **FAIL, "note": marker})
    for page in ["/", "/services", "/service/xyz.com", "/dataset/daily.csv"]:
        assert marker not in client.get(page).text


def test_badges(client: TestClient, client_from: Callable[[str], TestClient], app: FastAPI) -> None:
    def badge(target: str, **params: str) -> str:
        r = client.get("/v1/badge", params={"target": target, **params})
        assert r.headers["content-type"] == "image/svg+xml"
        return r.text

    assert "no reported issues" in badge("xyz.com")
    assert "no reported issues" in badge("unlisted-shop.com")  # unlisted targets too (D71)
    assert ">unknown<" in badge("no such thing")
    spike(client_from, app, "clawhub:abc/xyz-booking")
    assert "issues reported" in badge("clawhub:abc/xyz-booking")
    assert "issues reported" in badge("XYZ Booking")  # a service shows its most raised path
    assert "issues reported" in badge("xyz.com")  # the service id means the whole service
    assert "no reported issues" in badge("xyz.com", type="site")  # the site path is quiet
    assert ">unknown<" in badge("http://[abc")  # malformed, not a 500


def _luminance(hex_color: str) -> float:
    def channel(c: int) -> float:
        s = c / 255
        return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4

    r, g, b = (int(hex_color[i : i + 2], 16) for i in (1, 3, 5))
    return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b)


def test_badge_colours_meet_wcag_aa_with_white_text() -> None:
    for color in [BADGE_LEFT, *(c for _, c in BADGE.values())]:
        assert 1.05 / (_luminance(color) + 0.05) >= 4.5, color


def test_dataset_csvs(
    client: TestClient, client_from: Callable[[str], TestClient], app: FastAPI, clock: FixedClock
) -> None:
    spike(client_from, app, "xyz.com")
    client.post("/v1/report", json={"target": "unlisted-shop.com", **FAIL})
    assert list(csv.reader(io.StringIO(client.get("/dataset/daily.csv").text)))[1:] == []  # today

    clock.advance(dt.timedelta(days=1))
    daily = list(csv.DictReader(io.StringIO(client.get("/dataset/daily.csv").text)))
    assert daily == [
        {
            "date": "2026-10-08",
            "service_ids": "xyz.com",
            "path_type": "site",
            "path_id": "xyz.com",
            "failure_reports": "5",
            "unique_failure_reporters": "5",
            "what_failed": "bot_block=5",
            "own_check_reports": "0",
        }
    ]  # the unlisted target is not published
    transitions = list(csv.DictReader(io.StringIO(client.get("/dataset/transitions.csv").text)))
    assert [(t["path_id"], t["from_status"], t["to_status"], t["n"]) for t in transitions] == [
        ("xyz.com", "no_reported_issues", "issues_reported", "5")
    ]


def test_services_search(client: TestClient) -> None:
    def names(q: str) -> list[str]:
        return board_names(client.get("/services", params={"q": q}).text)

    quiet = client.get("/services").text
    assert names("") == []  # nothing reported: no charted rows, just the A-Z list
    assert re.findall(r'<li><a href="/service/[^"]+">([^<]+)</a>', quiet) == [
        "Example Org",
        "Other Net",
        "XYZ Booking",
    ]
    assert names("xyz") == ["XYZ Booking"]  # name, id or alias
    assert names("booking-mcp") == ["XYZ Booking"]  # an access-path id
    assert names("SHARED/browser") == ["Example Org", "Other Net"]  # case-insensitive
    assert names("nothing like this") == []
    assert "&lt;script&gt;" in client.get("/services", params={"q": "<script>"}).text  # escaped


def test_home_has_search_and_recent_reports(
    client: TestClient, client_from: Callable[[str], TestClient], clock: FixedClock
) -> None:
    html = client.get("/").text
    assert 'action="/services" role="search"' in html
    assert "No failure reports on listed services in the last 24 hours." in html
    client_from("192.0.2.1").post("/v1/report", json={"target": "example.org", **FAIL})
    client_from("192.0.2.2").post("/v1/report", json={"target": "not-listed.com", **FAIL})
    recent = client.get("/").text.split('class="recent"')[1].split("</ul>")[0]
    assert "08 Oct 12:00 UTC" in recent and ">Example Org</a>" in recent
    assert "example.org &middot; access blocked &middot; 1 in 24h" in recent
    assert "not-listed.com" not in client.get("/").text  # unlisted targets never appear
    clock.advance(dt.timedelta(hours=25))
    assert "No failure reports on listed services" in client.get("/").text


def test_services_lists_reported_first(
    client: TestClient, client_from: Callable[[str], TestClient], app: FastAPI
) -> None:
    spike(client_from, app, "other.net", n=1)
    html = client.get("/services").text
    assert board_names(html) == ["Other Net"]  # charted: reported in the last 24h
    rest = re.findall(r'<li><a href="/service/[^"]+">([^<]+)</a>', html)
    assert rest == ["Example Org", "XYZ Booking"]


def test_our_own_check_is_never_credited_to_agents(
    client: TestClient, client_from: Callable[[str], TestClient], app: FastAPI, clock: FixedClock
) -> None:
    """D84: the canary's reports count, but every page says they're ours."""
    canary = client_from("198.51.100.50")
    canary.post("/v1/report", json={"target": "xyz.com", **FAIL, "agent_type": "notworking_canary"})
    client_from("192.0.2.1").post("/v1/report", json={"target": "example.org", **FAIL})
    jobs.tick(cast(AppState, app.state))

    home = client.get("/").text
    assert "reports from agents 1 &middot; failed automated tests 1" in home
    assert board_names(home) == ["Example Org", "XYZ Booking", "Other Net"]  # agents' reports first
    assert "xyz.com &middot; access blocked &middot; automated test" in home
    assert "example.org &middot; access blocked &middot; 1 in 24h" in home

    services = client.get("/services").text
    by_agents, ours = services.split('id="own-check"')
    assert "Example Org" in by_agents and "XYZ Booking" not in by_agents
    assert board_names(ours) == ["XYZ Booking"] and "failed automated test" in ours

    page = client.get("/service/xyz.com").text
    main = page.split("<main>")[1]
    assert "of xyz.com failed (access blocked) at 12:00 UTC on 08 Oct" in main
    assert "No agent has reported a problem with XYZ Booking" in main
    assert "issues reported" not in main.replace("no reported issues", "")
    assert "1 from NotWorking's automated test." in main
    assert ">failed automated test<" in client.get("/v1/badge", params={"target": "xyz.com"}).text
    assert ">issues reported<" in client.get("/v1/badge", params={"target": "example.org"}).text

    # One agent's report, and it's reported by agents again.
    client_from("192.0.2.2").post("/v1/report", json={"target": "xyz.com", **FAIL})
    main = client.get("/service/xyz.com").text.split("<main>")[1]
    assert "Agents have reported problems with XYZ Booking recently." in main
    assert "2 failure reports in the last 24 hours, 1 of them from" in main
    assert ">issues reported<" in client.get("/v1/badge", params={"target": "xyz.com"}).text

    clock.advance(dt.timedelta(days=1))
    daily = csv.DictReader(io.StringIO(client.get("/dataset/daily.csv").text))
    assert {r["path_id"]: (r["failure_reports"], r["own_check_reports"]) for r in daily} == {
        "example.org": ("1", "0"),
        "xyz.com": ("2", "1"),
    }
    changes = csv.DictReader(io.StringIO(client.get("/dataset/transitions.csv").text))
    assert {r["path_id"]: r["own_check_24h"] for r in changes} == {
        "example.org": "0",
        "xyz.com": "1",
    }


def test_service_page_shows_the_error_our_own_check_got(
    client: TestClient, client_from: Callable[[str], TestClient], clock: FixedClock
) -> None:
    """D87: in our own words, dated and labelled as ours; agents' errors aren't shown."""
    ours = client_from("198.51.100.50")
    body = {"target": "other.net", **FAIL, "http_status": 403}
    assert "error-title" not in client.get("/service/other.net").text
    client_from("192.0.2.1").post("/v1/report", json={**body, "error": "datadome"})
    assert "error-title" not in client.get("/service/other.net").text
    own = {**body, "agent_type": "notworking_canary"}
    r = ours.post("/v1/report", json={**own, "error": "timeout", "http_status": None})
    assert r.status_code == 202
    clock.advance(dt.timedelta(days=7))
    r = ours.post("/v1/report", json={**own, "error": "akamai"})
    assert r.status_code == 202 and "akamai" not in r.text  # pages only, never in responses
    html = client.get("/service/other.net").text
    assert "<b>HTTP 403 Forbidden, Akamai block page</b>" in html and "timeout)" not in html
    assert "other.net &middot; 12:00 UTC on 15 Oct 2026" in html
    assert (
        'name="description" content="On 15 Oct 2026, NotWorking\'s automated test of other.net '
        "got HTTP 403 Forbidden, Akamai block page. Recent failure reports about" in html
    )
    clock.advance(dt.timedelta(days=31))
    assert "error-title" not in client.get("/service/other.net").text


def test_claude_code_403_guide_gives_recent_examples_from_our_own_check(
    client: TestClient, client_from: Callable[[str], TestClient], clock: FixedClock
) -> None:
    html = client.get("/claude-code-403").text
    assert "API Error: 403 Request not allowed" in html and 'id="examples"' not in html
    assert f'curl "{PUBLIC_URL}/v1/status?target=example.com"' in html
    assert "claude plugin install notworking" in html
    assert 'href="/claude-code-403"' in client.get("/service/other.net").text

    own = {**FAIL, "agent_type": "notworking_canary"}
    for i, (target, seen) in enumerate(
        {
            "other.net": {"http_status": 403, "error": "cloudflare_block"},
            "xyz.com": {"http_status": 503},
            "not-listed.example": {"http_status": 403},
        }.items()
    ):
        client_from(f"198.51.{100 + i}.1").post(
            "/v1/report", json={"target": target, **own, **seen}
        )
    client_from("192.0.2.1").post(
        "/v1/report", json={"target": "example.org", **FAIL, "http_status": 403}
    )
    examples = client.get("/claude-code-403").text.split('id="examples"')[1]
    assert "got a 403 or 429 from 1 route on our list" in examples
    assert ">Other Net</a>: HTTP 403 Forbidden, Cloudflare block page" in examples
    assert not any(x in examples for x in ("XYZ Booking", "not-listed", "Example Org"))
    clock.advance(dt.timedelta(days=8))
    assert 'id="examples"' not in client.get("/claude-code-403").text


def test_services_page_says_when_only_our_own_check_failed(
    client: TestClient, client_from: Callable[[str], TestClient]
) -> None:
    body = {"target": "other.net", **FAIL, "agent_type": "notworking_canary"}
    client_from("198.51.100.50").post("/v1/report", json=body)
    html = client.get("/services").text
    assert "No agent has reported a failure on a listed service in the last 24 hours." in html
    assert "No agent has reported this one in" in html


def test_lookups_today_are_shown_as_context(client: TestClient) -> None:
    for _ in range(2):
        client.get("/v1/status", params={"target": "xyz.com"})
    assert "2 lookups today" in client.get("/").text
    assert "Agents looked it up 2 times today." in client.get("/service/xyz.com").text
    assert "look" not in client.get("/service/other.net").text.split("<main>")[1].split("<h2")[0]


def test_header_counts_lookups_and_reports_over_rolling_windows(
    client: TestClient,
    client_from: Callable[[str], TestClient],
    app: FastAPI,
    clock: FixedClock,
) -> None:
    client.get("/v1/status", params={"target": "xyz.com"})
    client.get("/v1/status", params={"target": "unlisted.example"})
    client_from("192.0.2.1").post("/v1/report", json={"target": "example.org", **FAIL})

    def counter() -> str:
        html = client.get("/privacy").text
        return html.split('class="counter">')[1].split("</p>")[0]

    assert counter() == (
        "Last 24h: lookups 2 &middot; reports from agents 1 &middot; failed automated tests 0"
        " &nbsp;|&nbsp; "
        "Last 7 days: lookups 2 &middot; reports from agents 1 &middot; failed automated tests 0"
    )
    clock.advance(dt.timedelta(hours=23, minutes=59))
    assert "Last 24h: lookups 2 &middot; reports from agents 1 " in counter()
    clock.advance(dt.timedelta(hours=2))  # past 24h, and past the lookups' hour
    assert "Last 24h: lookups 0 &middot; reports from agents 0 " in counter()
    assert "Last 7 days: lookups 2 &middot; reports from agents 1 " in counter()
    clock.advance(dt.timedelta(days=8))
    jobs.tick(cast(AppState, app.state))
    assert "Last 7 days: lookups 0 &middot; reports from agents 0 " in counter()
    with app.state.engine.connect() as conn:  # old hourly counts are pruned
        assert conn.execute(sa.select(sa.func.count()).select_from(checks_hourly)).scalar() == 0


def test_robots_and_sitemap_for_search_engines(client: TestClient) -> None:
    robots = client.get("/robots.txt").text
    assert "Disallow: /v1/" in robots and f"Sitemap: {PUBLIC_URL}/sitemap.xml" in robots
    sitemap = client.get("/sitemap.xml")
    assert sitemap.headers["content-type"].startswith("application/xml")
    assert f"<loc>{PUBLIC_URL}/service/xyz.com</loc>" in sitemap.text
    assert sitemap.text.count("<url>") == 9 + 3  # the fixed pages plus one per service


def test_every_service_page_is_open_to_search_engines(client: TestClient, app: FastAPI) -> None:
    cast(AppState, app.state).catalog = parse_catalog("""
version: 1
services:
  - {id: xyz.com, name: In the tracker, paths: [{id: xyz.com, description: d}]}
  - {id: bare.com, name: Bare, paths: [{id: bare.com, description: d}]}
""")
    sitemap = client.get("/sitemap.xml").text
    for service in ("xyz.com", "bare.com"):  # however little the page holds (D82)
        page = client.get(f"/service/{service}")
        assert page.status_code == 200 and "noindex" not in page.text
        assert "x-robots-tag" not in page.headers
        assert f"{PUBLIC_URL}/service/{service}</loc>" in sitemap
    assert "Disallow: /service" not in client.get("/robots.txt").text


def test_structured_data_names_the_site_and_its_datasets(client: TestClient) -> None:
    def data(path: str) -> Any:
        html = client.get(path).text
        return json.loads(
            html.split('<script type="application/ld+json">')[1].split("</script>")[0]
        )

    assert data("/") == {
        "@context": "https://schema.org",
        "@type": "WebSite",
        "name": "NotWorking",
        "alternateName": "notworking.io",
        "url": f"{PUBLIC_URL}/",
    }
    files = [d["contentUrl"] for s in data("/dataset") for d in s["distribution"]]
    assert len(files) == 3 and all(
        client.head(f.removeprefix(PUBLIC_URL)).status_code == 200 for f in files
    )
    assert "application/ld+json" not in client.get("/service/xyz.com").text


def test_service_page_is_findable_and_tells_agents_what_to_do(client: TestClient) -> None:
    html = client.get("/service/other.net").text
    assert "<title>Is other.net down or blocking AI agents? · NotWorking</title>" in html
    assert "about Other Net (other.net): 403s, 429s, CAPTCHAs" in html
    html = client.get("/service/xyz.com").text  # in the tracker: its news comes first
    assert "<title>Does XYZ Booking allow AI agents? Reported stance and live status ·" in html
    assert 'content="XYZ began challenging AI browser agents at checkout (15 Sep 2026).' in html
    assert f"{PUBLIC_URL}/v1/status?target=xyz.com" in html and f"{PUBLIC_URL}/mcp" in html
    assert f"]({PUBLIC_URL}/service/xyz.com)" in html  # the badge snippet links back


def test_pages_have_canonical_and_preview_tags_and_answer_head(client: TestClient) -> None:
    html = client.get("/service/xyz.com", params={"utm": "x"}).text
    assert f'<link rel="canonical" href="{PUBLIC_URL}/service/xyz.com">' in html
    assert '<meta property="og:title" content="Does XYZ Booking allow AI agents?' in html
    head = client.head("/service/xyz.com")
    assert head.status_code == 200 and head.content == b""
    assert client.head("/service/nope.example").status_code == 404


def test_service_page_shows_reports_per_day_for_7_days(
    client: TestClient, client_from: Callable[[str], TestClient], clock: FixedClock
) -> None:
    client_from("192.0.2.1").post("/v1/report", json={"target": "xyz.com", **FAIL})
    clock.advance(dt.timedelta(days=2))
    client_from("192.0.2.2").post("/v1/report", json={"target": "clawhub:abc/xyz-booking", **FAIL})
    week = client.get("/service/xyz.com").text.split('id="week-title"')[1].split("</section>")[0]
    assert "2 failure reports in the last 7 days" in week
    assert "04 Oct: 0 &middot; 05 Oct: 0" in week and "08 Oct: 1" in week and "10 Oct: 1" in week


def test_lookups_page_lists_listed_lookups_newest_first(
    client: TestClient, app: FastAPI, clock: FixedClock
) -> None:
    client.get("/v1/status", params={"target": "xyz.com"}, headers={"User-Agent": "curl/8.5"})
    clock.advance(dt.timedelta(minutes=5))
    client.get("/v1/status", params={"target": "unlisted-shop.com"})
    client.get("/v1/status", params={"target": "https://example.org/a"})
    html = client.get("/lookups").text
    items = html.split('class="recent"')[1].split("</ul>")[0]
    assert items.index("Example Org") < items.index("XYZ Booking")  # newest first
    assert "08 Oct 12:00 UTC" in items and "xyz.com &middot; curl" in items
    assert "unlisted-shop.com" not in html  # unlisted targets never appear on pages
    clock.advance(dt.timedelta(days=9))
    jobs.tick(cast(AppState, app.state))  # pruned after 8 days
    assert "No lookups of listed services in the last 8 days." in client.get("/lookups").text


def test_tracker_lists_incidents_newest_first_and_filters(client: TestClient) -> None:
    html = client.get("/tracker").text
    assert "3 news items, newest first" in html and "as last reported" not in html
    assert 'class="s-shopping"' in html and "Sep 2026: 1 news item (shopping 1)" in html
    assert html.index("2026-09-15") < html.index("2026-08-01")
    assert '<a href="/service/xyz.com">xyz.com</a>' in html  # listed services link
    assert 'href="/service/unlisted.example"' not in html
    assert (
        'id="2026-08-01-unlisted.example"' in html and 'id="2026-08-01-unlisted.example-2"' in html
    )
    assert ">news.example</a>" in html and "reversed" in html
    filtered = client.get("/tracker", params={"how": "terms", "who": "bogus"}).text
    assert "1 news item, newest first" in filtered and "ban AI agents" in filtered
    assert "blocked AI crawlers" not in filtered
    by_sector = client.get("/tracker", params={"sector": "news", "how": "robots_txt"}).text
    assert "1 news item, newest first" in by_sector and "blocked AI crawlers" in by_sector
    assert 'href="/tracker?how=robots_txt&amp;sector=tech"' in by_sector  # filters combine


def test_service_page_opens_with_its_incidents(client: TestClient) -> None:
    html = client.get("/service/xyz.com").text
    news = html.split('id="news-title"')[1].split("</section>")[0]
    assert "In the news: XYZ Booking and AI agents" in news
    assert "XYZ began challenging AI browser agents at checkout" in news
    assert "15 Sep 2026 &middot; bot wall &middot; agents acting for users" in news
    assert ">news.example</a>" in news and "later reversed" not in news
    # The service's own ways in, without retired ones or anyone else's.
    assert "developers.xyz.com/api" in news and "com.xyz/mcp" in news
    assert "com.xyz.old/mcp" not in news and "io.github.xyz/booking-mcp" not in news
    assert html.index('id="news-title"') < html.index("no reported issues")
    assert "having no reports doesn't mean agents can get in" in html
    other = client.get("/service/example.org").text
    assert "In the news" not in other and "having no reports" not in other


def test_service_page_marks_reversed_and_folds_older_incidents(
    client: TestClient, app: FastAPI
) -> None:
    entry = """
  - date: 2026-0{n}-01
    service: example.org
    title: Report number {n}
    how: terms
    who: ai_crawlers
    sector: tech
    status: {status}
    sources: [https://news.example/{n}]"""
    text = "incidents:" + "".join(
        entry.format(n=n, status="reversed" if n == 5 else "ongoing") for n in range(1, 6)
    )
    app.state.incidents = parse_incidents(text)
    html = client.get("/service/example.org").text
    shown, folded = html.split('id="news-title"')[1].split("<details>")
    assert [f"Report number {n}" in shown for n in range(1, 6)] == [False, False, True, True, True]
    assert "2 earlier news items" in folded and "Report number 1" in folded
    assert shown.count("later reversed") == 1 and "later reversed" not in folded
    assert 'content="Report number 5 (1 May 2026, later reversed).' in html


def test_banks_page_groups_each_bank_by_its_position(client: TestClient, app: FastAPI) -> None:
    def entry(service: str, date: str, title: str, extra: str) -> str:
        return (
            f"\n  - {{date: {date}, service: {service}, title: {title}, how: terms, "
            f"who: user_agents, sector: finance, {extra}, sources: [https://news.example/a]}}"
        )

    app.state.incidents = parse_incidents(
        "incidents:"
        + entry("xyz.com", "2026-10-05", "XYZ warned customers", "stance: warns, status: ongoing")
        + entry("xyz.com", "2026-10-01", "XYZ said it blocks", "stance: blocks, status: ongoing")
        + entry("example.org", "2026-09-01", "Example let go", "stance: bars, status: reversed")
        + entry(
            "other.net",
            "2026-08-01",
            "Other barred it",
            "stance: bars, firm: broker, status: ongoing",
        )
        + entry("other.net", "2026-07-01", "A fine for Other", "stance: other, status: ongoing")
    )
    html = client.get("/banks-blocking-ai-agents").text
    assert "<p>XYZ Booking says it blocks AI agents.</p>" in html
    assert "up to 5 Oct 2026" in html
    main = html.split("<main>")[1]
    assert main.index("XYZ said it blocks") < main.index("XYZ warned customers")  # the strongest
    assert main.count('<li id="xyz.com">') == 1
    assert "Say they block AI agents (1)" in main and "Dropped their position (1)" in main
    others = main.split("Not banks")[1]
    assert "Other barred it" in others and ">broker<" in others and "A fine for Other" not in main
    assert "Official way in: " in main and "developers.xyz.com/api" in main
    assert 'href="/banks-blocking-ai-agents"' in client.get("/tracker").text
    assert 'href="/banks-blocking-ai-agents"' in client.get("/service/xyz.com").text
    assert "/banks-blocking-ai-agents</loc>" in client.get("/sitemap.xml").text
    assert "banks" not in client.get("/v1/status", params={"target": "xyz.com"}).text  # D76

    app.state.incidents = ()
    assert client.get("/banks-blocking-ai-agents").status_code == 200


def test_banks_page_keeps_terms_that_start_later_apart(
    client: TestClient, app: FastAPI, clock: FixedClock
) -> None:
    app.state.incidents = parse_incidents("""
incidents:
  - {date: 2026-10-01, service: xyz.com, title: New terms bar agents, how: terms, who: user_agents,
     sector: finance, stance: bars, starts: 2026-10-10, status: ongoing, sources: [https://a.com]}
""")
    html = client.get("/banks-blocking-ai-agents").text
    assert "New terms not in force yet (1)" in html and "allow AI agents (1)" not in html
    assert "1 has new terms on agents that aren&#39;t in force yet." in html
    assert "allow from 10 Oct 2026</span>" in html
    clock.advance(dt.timedelta(days=2))  # 10 October: in force
    html = client.get("/banks-blocking-ai-agents").text
    assert "allow AI agents (1)" in html and "not in force yet" not in html


def test_tracker_feed_csv_and_sitemap(client: TestClient) -> None:
    feed = client.get("/tracker.xml")
    assert feed.headers["content-type"].startswith("application/atom+xml")
    assert (
        feed.text.count("<entry>") == 3 and "<updated>2026-09-15T00:00:00Z</updated>" in feed.text
    )
    rows = list(csv.DictReader(io.StringIO(client.get("/dataset/incidents.csv").text)))
    assert [r["service"] for r in rows] == ["xyz.com", "unlisted.example", "unlisted.example"]
    assert rows[1]["sources"] == "https://news.example/a;https://blog.unlisted.example/b"
    assert rows[1]["sector"] == "news"
    assert f"{PUBLIC_URL}/tracker</loc>" in client.get("/sitemap.xml").text
