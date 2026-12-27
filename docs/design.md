# NotWorking design

NotWorking is Downdetector for AI agents. When a site, URL route, MCP server or skill fails
for an agent, NotWorking says in one call whether other agents are reporting the same problem,
lists the service's other known access paths, and takes anonymous failure reports. This page summarises how it
works and the decisions the code refers to (the `D` numbers in comments).

## The surface

- `GET /v1/status?target=…`: the status of any target, with the service's access paths when
  the target is listed.
- `POST /v1/report`: report that an access path failed. Only failures are reported.
- An MCP server at `/mcp` with the same two calls as tools, listed in the MCP Registry.
- The `notworking` skill and plugins for Claude Code, Codex, Copilot CLI, Gemini CLI and pi.
- A badge, human pages (front page, services, one page per service, methodology, the tracker)
  and an open dataset (CC BY 4.0).

## Principles

- **Statuses describe recent reports, not whether something works.** Like Downdetector.
- **Every word an agent reads comes from a steward.** Descriptions, option text and fixed
  strings are reviewed in pull requests. Report notes are never shown to anyone.
- **No raw IP addresses anywhere, logs included.** Reporters are identified only by salted
  fingerprints of their network that rotate daily.
- **Curation never gates reporting or checking.** Any target can be reported and checked; the
  catalogue adds names, descriptions and alternative paths.
- **Deterministic and explainable.** Statuses come from report counts, a Poisson test and diversity rules,
  not ML, and every change is logged with its inputs.

## Architecture

One small VM runs the app (FastAPI, SQLite) behind Caddy, with Litestream replicating the
database to Cloudflare R2. A background loop in the app runs the detector every 5 minutes.
Pushes to `main` deploy automatically after CI passes. See `CLAUDE.md` for the code map.

## Decisions referenced in the code

| ID | Decision |
|---|---|
| D16 | Status ladder per access path: `no_reported_issues`, `issues_reported`, `many_issues_reported`, all from reports. |
| D19 | A raised status steps down only after 6 calm 5-minute checks in a row (30 minutes). |
| D20 | `issues_reported`: at least one failure report in the last 24 hours. `many_issues_reported` uses the last hour: at least 15 distinct reporters, a Poisson chance under 1 in a million against the path's 7-day baseline (floor 0.5 per hour), and the diversity rules. |
| D21 | Reporter and network fingerprints are salted hashes of the IPv4 /24 or IPv6 /48 and a coarse user-agent family. Salts rotate daily and are deleted after 2 days. The lookup log's network fingerprint uses its own salt, kept only in memory. The client IP is trusted only from our own proxy. |
| D24 | Reports on unlisted targets are stored and counted. |
| D25 | A report `signature` field is accepted but carries no weight until verification exists. |
| D27 | Report notes are scrubbed and stored, and never shown to agents or on pages. |
| D34 | The MCP server: streamable HTTP at `/mcp`, tools `check_status` and `report`, with option values generated into the tool descriptions. |
| D42 | Human pages are server-rendered, with inline SVG charts and a basic search on the services page. |
| D43 | The skill is published on ClawHub and skills.sh, with a bundled fallback copy of the what_failed values. |
| D46 | Discoverability: the MCP Registry, a server card at `/mcp/server-card`, `llms.txt`, OpenAPI and the skill hubs. |
| D47 | `target` accepts anything (a URL, an access-path id, a name); the server infers the type and normalises it. |
| D48 | The badge: a flat SVG, `notworking \| <status>`, with colours that meet WCAG AA. |
| D51 | Our canary reports as `agent_type: notworking_canary`, with no extra weight. Labelled as ours everywhere (D84). |
| D54 | Deploys: CI builds the image, pushes it to GHCR and restarts the stack over SSH. |
| D55 | The catalogue (`catalog/services.yaml`) lists services, their access paths, descriptions and aliases. A target in it is listed. |
| D56 | Statuses are about recent reports; we never claim a path works or doesn't. |
| D57 | Rate limits: one report per reporter per target per 10 minutes, and 60 per reporter per hour. Over that, 429 with `Retry-After`. |
| D58 | The service view: looking up any path returns the whole service, every access path with its status and counts (the last hour, with the last 24 hours and 7 days as context), the what_failed values and a request to report. |
| D59 | Agent-facing text is written by stewards and reviewed. Descriptions say what a path is, in at most 200 characters, and never tell an agent to use it. |
| D60 | Access paths are listed alphabetically, never ranked. Stewards can mark a path as no longer working since a date. |
| D61 | Lookups match exactly after normalising first, then by service name or alias. |
| D62 | A report counts against one access path. |
| D64 | Daily usage counters for lookups and reports (counts only), including misses as normalised ids. |
| D65 | `agentdown stats` prints a usage summary for stewards. |
| D66 | Every status response carries `as_of` and an `about` link to the methodology page. |
| D67 | A route can be a whole subdomain (like `mail.google.com`) or a domain plus a path prefix. Routes match on the exact host. |
| D68 | The product is NotWorking at notworking.io. Internal code names stay `agentdown`. |
| D71 | Any parseable target can be reported and checked. An unlisted target returns its own counts and status with `listed: false`, and stays off the pages and dataset. |
| D72 | The catalogue is curated by stewards: service grouping, descriptions and alternative access paths. A service may have only its website as a known path, or MCP servers and skills too. |
| D75 | The canary honours robots.txt: it never fetches a disallowed page, and reports the disallow as `robots_disallow`. |
| D76 | The tracker: steward-curated news reports of services prohibiting or restricting AI bots' or agents' access, including stated positions, liability terms, support channels and regulator actions (`catalog/incidents.yaml`), on `/tracker`, service pages, a feed and `incidents.csv`. Never in agent responses. |
| D77 | The Claude Code plugin's hook (`hooks/`, generated by `publish.py`): after a WebFetch 403 or 429 from a public host, it reports the host as `bot_block` with `agent_type: claude` and tells the agent with fixed text. No IPs, single labels or internal names; quiet behind a proxy or custom CA certificates (except in Anthropic's cloud sessions), where the 403 may be the user's own network; off with `NOTWORKING_AUTO_REPORT=0`. |
| D78 | A path can be marked `official`: published by the service itself. An MCP Registry name on the service's own domain is marked automatically; stewards mark the rest. An official route is the service's page about its API, MCP server or partner programme, and its description says what it needs (a key, payment or approval). Shown in responses and on service pages; paths stay alphabetical. |
| D79 | The reply to a report carries `ways_in`: up to three of the service's official paths (D78) as one line of catalogue text, without the path reported, retired paths and MCP servers with recent failure reports. The Claude Code hook (D77) adds it to what it tells the agent. No tracker facts (D76), and the report itself is unchanged. |
| D80 | A service page with tracker entries (D76) opens with them, newest first: what was reported, the date, the kind, the sources and whether it was later reversed, then the service's official ways in (D78). Live report status follows under its own heading, and the page says the two are separate. |
| D81 | A tracker entry's `service` is the id of a listed service, so every entry links to a service page. A service used at more than one domain lists each as an access path. |
| D82 | Every service page is open to search engines and in the sitemap, however little it holds, because a search is how an agent or developer who doesn't know NotWorking finds it. (For three days in December 2026, pages with nothing of their own carried `noindex`.) |
| D83 | A site's description says in one line what the service is. Without one, a fixed line says which pages the path covers; it never guesses what the service does. |
| D84 | A report from our own canary (D51) counts like any other, so statuses and existing fields keep their meaning, but it is always labelled, on pages and in responses as NotWorking's automated test. The API adds `own_check_reports`, `own_check_reports_24h` and `own_check_reports_7d` to a path when they aren't zero, and `summary` never credits our check's findings to other agents. When a path's only reports in the last 24 hours are ours, pages and the badge say "failed automated test" instead of "issues reported". The header, `/services` and the dataset count the two apart. |
| D85 | `/banks-blocking-ai-agents` answers "Which banks block AI agents?" from the tracker's finance entries (D76). Each carries a steward's `stance`, which keeps "says it blocks", "reported to block" and "doesn't allow" apart, and `firm` when it isn't a bank. A bank is listed once, under its strongest ongoing entry, with the date and sources of each. Terms that start later (`starts`) sit in a group of their own until that day. For people only: never in agent responses. |
| D86 | Words on pages: an access path is a "route", and one the service itself offers (D78) is an "official way in". What failed is shown in words, a tracker entry is a "news item", so "report" only means a failure report, and the menu says "Who blocks agents", "How it works", "Data" and "For agents". API fields and values, and the text about them, keep their names. |
| D87 | Our own canary records the error it gets: a report can carry `http_status` (400 or above) and `error`, one of a fixed list (`core/errors.py`) of block pages and connection errors in our own words. A site's own text is never stored or shown. A service's page shows what the test got on its latest failed visit to each route in the last 30 days, labelled as ours (D84). For people only: not in agent responses. |
| D88 | `/claude-code-403` explains each 403 message in Claude Code: who refused the request and what to do. It gives examples from what our own canary got in the last 7 days (D87), and never describes ways round a block. Linked from every service page and `/llms.txt`. |
