from __future__ import annotations

import pytest
import requests

from scholar_counter.config import Settings
from scholar_counter.scraper import (
    PAGE_SIZE,
    RateLimited,
    ScrapeError,
    fetch_citations,
    fetch_from_serpapi,
    parse_page,
    parse_serpapi,
)


def row(title: str, citations: str) -> str:
    return (
        '<tr class="gsc_a_tr">'
        f'<td class="gsc_a_t"><a class="gsc_a_at">{title}</a></td>'
        f'<td class="gsc_a_c"><a class="gsc_a_ac">{citations}</a></td>'
        "</tr>"
    )


def page(*rows: str) -> str:
    return f"<table><tbody>{''.join(rows)}</tbody></table>"


def test_parses_titles_and_counts():
    assert parse_page(page(row("Deep Nets", "42"), row("Wide Nets", "7"))) == {
        "Deep Nets": 42,
        "Wide Nets": 7,
    }


def test_blank_citation_cell_counts_as_zero():
    assert parse_page(page(row("Brand New Paper", ""))) == {"Brand New Paper": 0}


def test_row_without_citation_link_counts_as_zero():
    html = page('<tr class="gsc_a_tr"><td><a class="gsc_a_at">Untracked</a></td></tr>')
    assert parse_page(html) == {"Untracked": 0}


def test_ignores_rows_with_no_title():
    assert parse_page(page('<tr class="gsc_a_tr"><td>filler</td></tr>')) == {}


def test_empty_document_yields_nothing():
    assert parse_page("<html><body></body></html>") == {}


class FakeResponse:
    PROFILE_URL = "https://scholar.google.com/citations"

    def __init__(self, body: str, status_code: int = 200, url: str = PROFILE_URL) -> None:
        self.content = body.encode()
        self.status_code = status_code
        self.url = url

    def raise_for_status(self) -> None:
        return None


class FakeSession:
    """Serves a queue of page bodies and records the params it was called with."""

    def __init__(self, bodies: list[str]) -> None:
        self._bodies = bodies
        self.calls: list[dict] = []

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls.append(params or {})
        return FakeResponse(self._bodies.pop(0) if self._bodies else page())

    def close(self) -> None:
        return None


def test_stops_on_short_page():
    session = FakeSession([page(row("Only Paper", "3"))])
    result = fetch_citations(Settings(), session=session)

    assert result == {"Only Paper": 3}
    assert len(session.calls) == 1, "a partial page means there is nothing more to fetch"


def test_follows_pagination_until_exhausted():
    full = page(*(row(f"Paper {i}", str(i)) for i in range(PAGE_SIZE)))
    session = FakeSession([full, page(row("Last", "1"))])

    result = fetch_citations(Settings(), session=session)

    assert len(result) == PAGE_SIZE + 1
    assert [call["cstart"] for call in session.calls] == [0, PAGE_SIZE]


def test_empty_profile_raises():
    with pytest.raises(ScrapeError, match="No papers found"):
        fetch_citations(Settings(), session=FakeSession([page()]))


def test_network_failure_raises_scrape_error():
    class BrokenSession(FakeSession):
        def get(self, *args, **kwargs):
            raise requests.ConnectionError("no route to host")

    with pytest.raises(ScrapeError, match="Failed to fetch"):
        fetch_citations(Settings(), session=BrokenSession([]))


def test_bot_check_redirect_is_reported_as_rate_limiting():
    """Google answers 429 and redirects to /sorry/ rather than the profile."""

    class BlockedSession(FakeSession):
        def get(self, *args, **kwargs):
            return FakeResponse("<html>captcha</html>", 429, "https://www.google.com/sorry/index")

    with pytest.raises(RateLimited, match="block page"):
        fetch_citations(Settings(), session=BlockedSession([]))


def test_rate_limiting_is_a_scrape_error():
    assert issubclass(RateLimited, ScrapeError)


@pytest.mark.parametrize("status", [403, 429])
def test_block_statuses_are_reported_as_rate_limiting(status):
    """403 is what Google returns to an egress IP it will not serve; a raw
    HTTP error hid that this is a blocking condition, not a bad request."""

    class BlockedSession(FakeSession):
        def get(self, *args, **kwargs):
            return FakeResponse("<html>blocked</html>", status)

    with pytest.raises(RateLimited, match="refused this request"):
        fetch_citations(Settings(), session=BlockedSession([]))


def test_block_message_points_at_the_egress_ip():
    class BlockedSession(FakeSession):
        def get(self, *args, **kwargs):
            return FakeResponse("<html>blocked</html>", 403)

    with pytest.raises(RateLimited, match="egress IP"):
        fetch_citations(Settings(), session=BlockedSession([]))


# --- SerpApi fallback -------------------------------------------------------

KEY = "s3cret-key"


def article(title: str, citations: int | None) -> dict:
    cited_by = {"link": "https://scholar.google.com/x"}
    if citations is not None:
        cited_by["value"] = citations
    return {"title": title, "cited_by": cited_by}


class JsonResponse:
    def __init__(self, payload, status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code
        self.content = b""
        self.url = "https://serpapi.com/search.json"

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


class RoutingSession:
    """Scholar refuses every request; SerpApi serves a queue of payloads."""

    def __init__(self, payloads: list, scholar_status: int = 403) -> None:
        self._payloads = payloads
        self.scholar_status = scholar_status
        self.serpapi_calls: list[dict] = []
        self.scholar_calls = 0

    def get(self, url, params=None, headers=None, timeout=None):
        if "serpapi.com" in url:
            self.serpapi_calls.append(params or {})
            payload = self._payloads.pop(0)
            if isinstance(payload, JsonResponse):
                return payload
            return JsonResponse(payload)
        self.scholar_calls += 1
        return FakeResponse("<html>blocked</html>", self.scholar_status)

    def close(self) -> None:
        return None


def test_parse_serpapi_reads_titles_and_counts():
    payload = {"articles": [article("Deep Nets", 42), article("Wide Nets", 7)]}
    assert parse_serpapi(payload) == {"Deep Nets": 42, "Wide Nets": 7}


def test_parse_serpapi_counts_an_uncited_paper_as_zero():
    payload = {"articles": [article("Brand New", None), {"title": "Bare"}]}
    assert parse_serpapi(payload) == {"Brand New": 0, "Bare": 0}


def test_parse_serpapi_skips_untitled_articles_and_missing_list():
    assert parse_serpapi({"articles": [{"title": "  "}]}) == {}
    assert parse_serpapi({}) == {}


def test_blocked_scrape_without_a_key_still_raises():
    session = RoutingSession([])
    with pytest.raises(RateLimited):
        fetch_citations(Settings(), session=session)
    assert session.serpapi_calls == [], "no key, no fallback"


def test_blocked_scrape_falls_back_to_serpapi():
    session = RoutingSession([{"articles": [article("Deep Nets", 42)]}])
    settings = Settings(scholar_user_id="ABC", serpapi_key=KEY)

    assert fetch_citations(settings, session=session) == {"Deep Nets": 42}
    assert session.scholar_calls == 1, "Scholar itself is always tried first"
    call = session.serpapi_calls[0]
    assert call["engine"] == "google_scholar_author"
    assert call["author_id"] == "ABC"
    assert call["num"] == PAGE_SIZE
    assert call["api_key"] == KEY


def test_direct_success_does_not_spend_a_serpapi_search():
    session = FakeSession([page(row("Only Paper", "3"))])
    settings = Settings(serpapi_key=KEY)
    assert fetch_citations(settings, session=session) == {"Only Paper": 3}


def test_serpapi_follows_pagination_until_exhausted():
    full = {"articles": [article(f"Paper {i}", i) for i in range(PAGE_SIZE)]}
    session = RoutingSession([full, {"articles": [article("Last", 1)]}])

    result = fetch_from_serpapi(Settings(serpapi_key=KEY), session=session)

    assert len(result) == PAGE_SIZE + 1
    assert [call["start"] for call in session.serpapi_calls] == [0, PAGE_SIZE]


def test_serpapi_no_results_after_a_full_page_ends_pagination():
    """A profile of exactly 100 papers makes the second page come back empty."""
    full = {"articles": [article(f"Paper {i}", i) for i in range(PAGE_SIZE)]}
    empty = {"error": "Google hasn't returned any results for this query."}
    session = RoutingSession([full, empty])

    assert len(fetch_from_serpapi(Settings(serpapi_key=KEY), session=session)) == PAGE_SIZE


def test_serpapi_error_is_a_scrape_error_naming_both_failures():
    out_of_searches = JsonResponse({"error": "Your account has run out of searches."}, 429)
    session = RoutingSession([out_of_searches])
    settings = Settings(serpapi_key=KEY)

    with pytest.raises(ScrapeError) as caught:
        fetch_citations(settings, session=session)

    message = str(caught.value)
    assert "refused this request (403)" in message
    assert "run out of searches" in message


def test_serpapi_non_json_answer_is_a_scrape_error():
    session = RoutingSession([JsonResponse(ValueError("not json"), 502)])
    with pytest.raises(ScrapeError, match="502 without JSON"):
        fetch_from_serpapi(Settings(serpapi_key=KEY), session=session)


def test_serpapi_empty_profile_raises():
    session = RoutingSession([{"articles": []}])
    with pytest.raises(ScrapeError, match="no papers"):
        fetch_from_serpapi(Settings(serpapi_key=KEY), session=session)


def test_serpapi_network_error_never_reveals_the_key():
    """requests quotes the full URL, query string included, in its errors."""

    class LeakySession(RoutingSession):
        def get(self, url, params=None, headers=None, timeout=None):
            if "serpapi.com" in url:
                raise requests.ConnectionError(f"Max retries exceeded with url: /?api_key={KEY}")
            return super().get(url, params, headers, timeout)

    with pytest.raises(ScrapeError) as caught:
        fetch_citations(Settings(serpapi_key=KEY), session=LeakySession([]))

    assert KEY not in str(caught.value)
    serpapi_error = caught.value.__cause__
    assert KEY not in str(serpapi_error)
    assert serpapi_error.__cause__ is None, "the raw error must not be chained"
    assert serpapi_error.__suppress_context__, "nor shown as context in a traceback"
