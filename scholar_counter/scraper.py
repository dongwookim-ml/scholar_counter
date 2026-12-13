"""Fetch citation counts from a Google Scholar profile.

Scholar is scraped directly first. Google refuses most datacenter IPs, GitHub's
runners included, so when a SerpApi key is configured a refused or failed
direct fetch falls back to SerpApi's Google Scholar Author API, which serves
the same profile table from IPs Google accepts.
"""

from __future__ import annotations

import logging
from typing import Any

import requests
from bs4 import BeautifulSoup

from .config import Settings

logger = logging.getLogger(__name__)

# Scholar accepts up to 100 rows per request; the default is 20. SerpApi's
# author engine has the same ceiling for its `num` parameter.
PAGE_SIZE = 100
# Safety net so a markup change cannot turn pagination into an infinite loop.
MAX_PAGES = 20


class ScrapeError(RuntimeError):
    """Raised when the profile cannot be fetched or parsed."""


class RateLimited(ScrapeError):
    """Google served its bot-check page instead of the profile."""


# 429 is explicit rate limiting; 403 is what Google returns to an egress IP
# it has decided not to serve, which is the usual answer for datacenter ranges.
BLOCKED_STATUSES = frozenset({403, 429})

SERPAPI_URL = "https://serpapi.com/search.json"
# SerpApi's answer when a page offset runs past the last article.
SERPAPI_NO_RESULTS = "hasn't returned any results"


def _is_bot_check(response: requests.Response) -> bool:
    """True when Google served a block page instead of the profile."""
    return response.status_code in BLOCKED_STATUSES or "/sorry/" in response.url


def parse_page(html: str | bytes) -> dict[str, int]:
    """Extract ``{title: citation_count}`` from one profile page."""
    soup = BeautifulSoup(html, "html.parser")
    papers: dict[str, int] = {}

    for row in soup.select("tr.gsc_a_tr"):
        title_el = row.select_one("a.gsc_a_at")
        if title_el is None:
            continue
        title = title_el.get_text(strip=True)
        if not title:
            continue
        cite_el = row.select_one("a.gsc_a_ac")
        cite_text = cite_el.get_text(strip=True) if cite_el is not None else ""
        papers[title] = int(cite_text) if cite_text.isdigit() else 0

    return papers


def fetch_citations(settings: Settings, session: requests.Session | None = None) -> dict[str, int]:
    """Fetch every paper on the profile, via SerpApi if Google refuses us."""
    try:
        return fetch_from_scholar(settings, session)
    except ScrapeError as direct:
        if not settings.serpapi_key:
            raise
        logger.warning("Direct fetch failed; falling back to SerpApi. (%s)", direct)
        try:
            results = fetch_from_serpapi(settings, session)
        except ScrapeError as exc:
            raise ScrapeError(f"{direct} The SerpApi fallback also failed: {exc}") from exc
        logger.info("Fetched %d papers via SerpApi.", len(results))
        return results


def fetch_from_scholar(
    settings: Settings, session: requests.Session | None = None
) -> dict[str, int]:
    """Scrape every paper from the profile page itself, following pagination."""
    owns_session = session is None
    session = session or requests.Session()
    results: dict[str, int] = {}

    try:
        for page in range(MAX_PAGES):
            params = {"cstart": page * PAGE_SIZE, "pagesize": PAGE_SIZE}
            try:
                response = session.get(
                    settings.profile_url,
                    params=params,
                    headers=settings.request_headers,
                    timeout=settings.request_timeout,
                )
                if _is_bot_check(response):
                    raise RateLimited(
                        f"Google Scholar refused this request ({response.status_code}) and "
                        "served a block page instead of the profile. This is usually the "
                        "egress IP rather than the request; a later run from a different "
                        "host normally succeeds."
                    )
                response.raise_for_status()
            except requests.RequestException as exc:
                raise ScrapeError(f"Failed to fetch Google Scholar profile: {exc}") from exc

            batch = parse_page(response.content)
            if not batch:
                break
            results.update(batch)
            if len(batch) < PAGE_SIZE:
                break
        else:
            logger.warning("Stopped after %d pages; profile may be truncated.", MAX_PAGES)
    finally:
        if owns_session:
            session.close()

    if not results:
        raise ScrapeError(
            "No papers found. Google Scholar may be rate-limiting this IP, "
            "or the profile ID may be wrong."
        )

    return results


def _citation_count(article: dict[str, Any]) -> int:
    """SerpApi gives an int, or omits the value for an uncited paper."""
    value = (article.get("cited_by") or {}).get("value")
    if isinstance(value, int):
        return value
    text = str(value or "").strip()
    return int(text) if text.isdigit() else 0


def parse_serpapi(payload: dict[str, Any]) -> dict[str, int]:
    """Extract ``{title: citation_count}`` from one SerpApi author response."""
    papers: dict[str, int] = {}
    for article in payload.get("articles") or []:
        title = (article.get("title") or "").strip()
        if title:
            papers[title] = _citation_count(article)
    return papers


def fetch_from_serpapi(
    settings: Settings, session: requests.Session | None = None
) -> dict[str, int]:
    """Fetch every paper through SerpApi's Google Scholar Author API."""
    key = settings.serpapi_key
    if not key:
        raise ScrapeError("No SerpApi key is configured.")

    def redact(text: str) -> str:
        # The key travels in the query string, which requests quotes in its
        # exception messages. Never let it reach a log.
        return text.replace(key, "***")

    owns_session = session is None
    session = session or requests.Session()
    results: dict[str, int] = {}

    try:
        for page in range(MAX_PAGES):
            params = {
                "engine": "google_scholar_author",
                "author_id": settings.scholar_user_id,
                "start": page * PAGE_SIZE,
                "num": PAGE_SIZE,
                "api_key": key,
            }
            try:
                response = session.get(SERPAPI_URL, params=params, timeout=settings.request_timeout)
            except requests.RequestException as exc:
                raise ScrapeError(f"Failed to reach SerpApi: {redact(str(exc))}") from None

            try:
                payload = response.json()
            except ValueError:
                payload = None
            if not isinstance(payload, dict):
                raise ScrapeError(f"SerpApi answered {response.status_code} without JSON.")

            error = payload.get("error")
            if error:
                if results and SERPAPI_NO_RESULTS in str(error):
                    break  # the previous page was exactly full; nothing follows
                raise ScrapeError(f"SerpApi refused the request: {redact(str(error))}")
            if response.status_code != 200:
                raise ScrapeError(f"SerpApi answered {response.status_code}.")

            batch = parse_serpapi(payload)
            if not batch:
                break
            results.update(batch)
            if len(batch) < PAGE_SIZE:
                break
        else:
            logger.warning("Stopped after %d SerpApi pages; profile may be truncated.", MAX_PAGES)
    finally:
        if owns_session:
            session.close()

    if not results:
        raise ScrapeError("SerpApi returned no papers. The profile ID may be wrong.")

    return results
