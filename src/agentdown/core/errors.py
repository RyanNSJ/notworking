"""The kinds of error page and connection error a report can name (D87).

A closed list with our own wording: a site's text is never stored or shown, so it can't carry
instructions, personal data or our runner's address.
"""

from http import HTTPStatus

ERRORS = {
    # Connection errors: no HTTP answer.
    "dns_failed": "address not found (DNS error)",
    "timeout": "no answer in time (timeout)",
    "tls_error": "secure connection failed (TLS error)",
    "connection_failed": "connection refused or dropped",
    "too_many_redirects": "too many redirects",
    # Block and challenge pages.
    "cloudflare_challenge": 'Cloudflare challenge page (often titled "Just a moment...")',
    "cloudflare_block": 'Cloudflare block page (often titled "Attention Required!")',
    "datadome": "DataDome bot check",
    "perimeterx": "HUMAN (PerimeterX) bot check",
    "akamai": "Akamai block page",
    "imperva": "Imperva (Incapsula) bot check",
    "aws_waf": "AWS WAF bot check",
    "vercel": "Vercel Security Checkpoint",
    "access_denied": '"Access Denied" page',
}


def error_text(http_status: int | None, error: str | None) -> str:
    """The error in words, like `HTTP 403 Forbidden, Akamai block page`; empty if unknown."""
    parts = []
    if http_status is not None:
        try:
            parts.append(f"HTTP {http_status} {HTTPStatus(http_status).phrase}")
        except ValueError:  # not a standard code, like 520 or 999
            parts.append(f"HTTP {http_status}")
    if error in ERRORS:
        parts.append(ERRORS[error])
    return ", ".join(parts)
