# ruff: noqa: SLF001  (the resolver's private helpers and tunables are the unit under test)
"""
Letterboxd film page -> TMDB id resolution, and the no-title-fallback guard
for Letterboxd-sourced ids in process_media_item.

The HTTP layer (requests.get), the browser (SeleniumBase SB) and Seerr are
stubbed; the page parser, the resolver, the item builder and
process_media_item run for real.
"""

import logging
import sqlite3
from pathlib import Path

import pytest
import requests

from list_sync import blocklist, database, main
from list_sync.api import overseerr as overseerr_mod
from list_sync.api.overseerr import OverseerrClient
from list_sync.providers import SyncCancelledException, trakt
from list_sync.providers import letterboxd as lb

FIXTURES = Path(__file__).parent / "fixtures" / "letterboxd"


def fixture(slug):
    return (FIXTURES / f"{slug}.html").read_text(encoding="utf-8")


# No live Letterboxd page with data-tmdb-type="tv" was found on 2026-12-04:
# every sampled page, TV-mapped ones included, carries "movie" on <body>.
# This page is constructed so the "tv" branch of the parser is still pinned.
SYNTHETIC_TV_PAGE = (
    '<html><body class="film backdropped" data-type="film" '
    'data-tmdb-type="tv" data-tmdb-id="4613">'
    '<p class="text-link text-footer"><a href="https://www.themoviedb.org/tv/4613/" '
    'class="micro-button track-event" data-track-action="TMDB">TMDB</a></p>'
    "</body></html>"
)

# Constructed: body attributes present, external-links paragraph absent.
SYNTHETIC_NO_LINK_PAGE = (
    '<html><body class="film" data-type="film" data-tmdb-type="movie" '
    'data-tmdb-id="812583"></body></html>'
)


class FakeResponse:
    def __init__(self, status_code, text="", headers=None):
        self.status_code = status_code
        self.text = text
        self.headers = headers or {}


class FakeHTTP:
    """Scripted stand-in for requests.get: pops one outcome per call."""

    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = []

    def __call__(self, url, headers=None, timeout=None, **kwargs):
        self.calls.append({"url": url, "headers": headers, "timeout": timeout})
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    lb._TMDB_CACHE.clear()
    sleeps = []
    monkeypatch.setattr(lb, "_last_fetch_at", [0.0])
    monkeypatch.setattr(lb, "_sleep", sleeps.append)
    monkeypatch.setattr(lb, "check_and_raise_if_cancelled", lambda: None)
    yield sleeps
    lb._TMDB_CACHE.clear()


def install_http(monkeypatch, outcomes):
    fake = FakeHTTP(outcomes)
    monkeypatch.setattr(lb.requests, "get", fake)
    return fake


def lb_item(slug, title="Some Film", year=2025):
    return {"title": title, "media_type": "movie", "year": year, "film_id": "1", "slug": slug}


# --- parser on saved pages -------------------------------------------------

def test_parser_reads_movie_page():
    assert lb.parse_tmdb_from_film_page(fixture("wake-up-dead-man")) == ("812583", "movie")


def test_parser_maps_tv_type():
    assert lb.parse_tmdb_from_film_page(SYNTHETIC_TV_PAGE) == ("4613", "tv")


def test_parser_accepts_body_attributes_without_external_link():
    assert lb.parse_tmdb_from_film_page(SYNTHETIC_NO_LINK_PAGE) == ("812583", "movie")


def test_parser_refuses_body_id_that_disagrees_with_tmdb_link():
    # Live page: body says movie 331214, the TMDB button says tv/4613.
    assert lb.parse_tmdb_from_film_page(fixture("band-of-brothers")) is None


def test_parser_refusal_is_caused_by_the_link_disagreement():
    # Same page minus the TMDB button: the body id alone is accepted, so the
    # refusal above comes from the disagreement, not from a parse miss.
    page = fixture("band-of-brothers").replace("https://www.themoviedb.org/tv/4613/", "#")
    assert lb.parse_tmdb_from_film_page(page) == ("331214", "movie")


def test_parser_refuses_empty_body_id():
    assert lb.parse_tmdb_from_film_page(fixture("chernobyl")) is None
    page = fixture("chernobyl").replace('data-tmdb-id=""', 'data-tmdb-id="87108"').replace(
        'data-tmdb-type="movie"', 'data-tmdb-type="tv"')
    assert lb.parse_tmdb_from_film_page(page) == ("87108", "tv")


def test_parser_ignores_body_literal_before_the_real_tag():
    # The fixtures' leading comment mentions "<body>"; a page whose first
    # "<body" is not the real tag must still resolve.
    page = "<!-- <body> --><script>var s='<body class=x>';</script>" + SYNTHETIC_NO_LINK_PAGE
    assert lb.parse_tmdb_from_film_page(page) == ("812583", "movie")


# --- item building ---------------------------------------------------------

def test_movie_item_gets_string_tmdb_id(monkeypatch):
    http = install_http(monkeypatch, [FakeResponse(200, fixture("wake-up-dead-man"))])
    items = [lb_item("wake-up-dead-man", "Wake Up Dead Man: A Knives Out Mystery")]
    lb._attach_tmdb_ids(items)
    assert items[0]["tmdb_id"] == "812583"
    assert isinstance(items[0]["tmdb_id"], str)
    assert items[0]["media_type"] == "movie"
    assert items[0]["id_source"] == "letterboxd"
    assert items[0]["title"] == "Wake Up Dead Man: A Knives Out Mystery"
    assert http.calls[0]["url"] == "https://letterboxd.com/film/wake-up-dead-man/"
    assert "Mozilla" in http.calls[0]["headers"]["User-Agent"]
    assert http.calls[0]["timeout"]


def test_tv_item_gets_tv_media_type(monkeypatch):
    install_http(monkeypatch, [FakeResponse(200, SYNTHETIC_TV_PAGE)])
    items = [lb_item("some-series")]
    lb._attach_tmdb_ids(items)
    assert items[0]["tmdb_id"] == "4613"
    assert items[0]["media_type"] == "tv"


@pytest.mark.parametrize("slug", ["chernobyl", "band-of-brothers"])
def test_unresolved_item_is_kept_unchanged_with_warning(monkeypatch, caplog, slug):
    install_http(monkeypatch, [FakeResponse(200, fixture(slug))])
    item = lb_item(slug)
    before = dict(item)
    items = [item]
    with caplog.at_level(logging.WARNING):
        lb._attach_tmdb_ids(items)
    assert items == [{**before, "letterboxd_unresolved": lb.UNRESOLVED_NO_ID}]
    assert any(r.levelno == logging.WARNING and slug in r.getMessage() for r in caplog.records)


def test_boundaries_empty_list_and_zero_id(monkeypatch):
    http = install_http(monkeypatch, [])
    lb._attach_tmdb_ids([])
    assert http.calls == []
    # Live twin-peaks-the-return links themoviedb.org/tv/0/; a 0 id is never an answer.
    zero = SYNTHETIC_TV_PAGE.replace("4613", "0")
    assert lb.parse_tmdb_from_film_page(zero) is None


def test_item_without_slug_is_kept(monkeypatch):
    http = install_http(monkeypatch, [])
    item = lb_item(None)
    before = dict(item)
    lb._attach_tmdb_ids([item])
    assert item == {**before, "letterboxd_unresolved": lb.UNRESOLVED_NO_ID}
    assert http.calls == []


# --- cache, retry, give-up ---------------------------------------------------

def test_cache_second_resolution_does_no_http(monkeypatch):
    http = install_http(monkeypatch, [FakeResponse(200, fixture("wake-up-dead-man"))])
    assert lb.resolve_tmdb("wake-up-dead-man") == ("812583", "movie")
    assert lb.resolve_tmdb("wake-up-dead-man") == ("812583", "movie")
    items = [lb_item("wake-up-dead-man"), lb_item("wake-up-dead-man")]
    lb._attach_tmdb_ids(items)
    assert [i["tmdb_id"] for i in items] == ["812583", "812583"]
    assert len(http.calls) == 1


def test_cache_entry_expires(monkeypatch):
    http = install_http(monkeypatch, [FakeResponse(200, fixture("wake-up-dead-man"))] * 2)
    now = [1000.0]
    monkeypatch.setattr(lb, "_now", lambda: now[0])
    lb.resolve_tmdb("wake-up-dead-man")
    now[0] += lb._TMDB_CACHE_TTL + 1
    lb.resolve_tmdb("wake-up-dead-man")
    assert len(http.calls) == 2


def test_polite_delay_between_uncached_fetches(monkeypatch, isolated):
    install_http(monkeypatch, [FakeResponse(200, fixture("wake-up-dead-man")),
                               FakeResponse(200, fixture("chernobyl"))])
    now = [5000.0]
    monkeypatch.setattr(lb, "_now", lambda: now[0])
    lb.resolve_tmdb("wake-up-dead-man")
    lb.resolve_tmdb("chernobyl")
    assert isolated
    assert isolated[-1] == pytest.approx(lb._POLITE_DELAY)


def test_retry_on_429_then_success(monkeypatch, isolated):
    http = install_http(monkeypatch, [
        FakeResponse(429, headers={"Retry-After": "3"}),
        FakeResponse(503),
        FakeResponse(200, fixture("wake-up-dead-man")),
    ])
    assert lb.resolve_tmdb("wake-up-dead-man") == ("812583", "movie")
    assert len(http.calls) == 3
    assert 3.0 in isolated  # Retry-After honoured


def test_timeout_is_retried(monkeypatch):
    http = install_http(monkeypatch, [
        requests.exceptions.Timeout("slow"),
        FakeResponse(200, fixture("wake-up-dead-man")),
    ])
    assert lb.resolve_tmdb("wake-up-dead-man") == ("812583", "movie")
    assert len(http.calls) == 2


def test_gives_up_after_bounded_retries_and_does_not_cache(monkeypatch, caplog):
    http = install_http(monkeypatch, [FakeResponse(502)] * (lb._MAX_ATTEMPTS + 1))
    items = [lb_item("wake-up-dead-man")]
    before = dict(items[0])
    with caplog.at_level(logging.WARNING):
        lb._attach_tmdb_ids(items)
    assert len(http.calls) == lb._MAX_ATTEMPTS
    assert items == [{**before, "letterboxd_unresolved": lb.UNRESOLVED_FETCH_FAILED}]
    assert any("wake-up-dead-man" in r.getMessage() for r in caplog.records if r.levelno == logging.WARNING)
    assert "wake-up-dead-man" not in lb._TMDB_CACHE


def test_404_is_not_retried(monkeypatch):
    http = install_http(monkeypatch, [FakeResponse(404)])
    assert lb.resolve_tmdb("no-such-film") is None
    assert len(http.calls) == 1
    assert lb._TMDB_CACHE["no-such-film"][1] is None


def test_cancellation_stops_resolution(monkeypatch):
    http = install_http(monkeypatch, [FakeResponse(200, fixture("wake-up-dead-man"))])

    def cancelled():
        raise SyncCancelledException

    monkeypatch.setattr(lb, "check_and_raise_if_cancelled", cancelled)
    with pytest.raises(SyncCancelledException):
        lb._attach_tmdb_ids([lb_item("wake-up-dead-man")])
    assert http.calls == []


def test_cancellation_is_checked_for_cached_items_too(monkeypatch):
    install_http(monkeypatch, [])
    lb._TMDB_CACHE["wake-up-dead-man"] = (lb._now(), ("812583", "movie"))

    def cancelled():
        raise SyncCancelledException

    monkeypatch.setattr(lb, "check_and_raise_if_cancelled", cancelled)
    item = lb_item("wake-up-dead-man")
    with pytest.raises(SyncCancelledException):
        lb._attach_tmdb_ids([item])
    assert "tmdb_id" not in item


# --- both provider paths (browser stubbed) -----------------------------------

class FakeElement:
    def __init__(self, attrs, child=None):
        self.attrs = attrs
        self.child = child

    def get_attribute(self, name):
        return self.attrs.get(name)

    def find_element(self, by, selector):
        if self.child is None:
            raise LookupError(self)
        return self.child


class FakeSB:
    """One page of results, no pagination; records opened URLs."""

    def __init__(self, list_elements, grid_elements):
        self.list_elements = list_elements
        self.grid_elements = grid_elements
        self.opened = []

    def __call__(self, **kwargs):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def open(self, url):
        self.opened.append(url)

    def wait_for_element_present(self, selector, timeout=None):
        return True

    def execute_script(self, *args):
        return None

    def sleep(self, seconds):
        return None

    def find_elements(self, selector):
        if selector == "div.react-component.figure[data-item-name]":
            return self.list_elements
        if selector == "li.griditem":
            return self.grid_elements
        return []


FILM_ATTRS = {"data-item-name": "Wake Up Dead Man: A Knives Out Mystery (2025)",
              "data-film-id": "1050225", "data-item-slug": "wake-up-dead-man"}


def test_regular_list_items_carry_tmdb_id(monkeypatch):
    sb = FakeSB([FakeElement(FILM_ATTRS)], [])
    monkeypatch.setattr(lb, "SB", sb)
    install_http(monkeypatch, [FakeResponse(200, fixture("wake-up-dead-man"))])
    items = lb.fetch_letterboxd_list("someone/some-list")
    assert sb.opened == ["https://letterboxd.com/someone/some-list/detail/"]
    assert len(items) == 1
    assert items[0]["tmdb_id"] == "812583"
    assert items[0]["media_type"] == "movie"
    assert items[0]["year"] == 2025


def test_watchlist_items_carry_tmdb_id(monkeypatch):
    sb = FakeSB([], [FakeElement({}, child=FakeElement(FILM_ATTRS))])
    monkeypatch.setattr(lb, "SB", sb)
    install_http(monkeypatch, [FakeResponse(200, fixture("wake-up-dead-man"))])
    items = lb.fetch_letterboxd_list("someone/watchlist")
    assert sb.opened == ["https://letterboxd.com/someone/watchlist"]
    assert [i["tmdb_id"] for i in items] == ["812583"]


# --- process_media_item: no title fallback for Letterboxd-sourced ids --------

class FakeSeerr:
    requester_user_id = "1"

    def __init__(self, by_id=None, by_title=None, id_outcome=None):
        self.by_id = by_id
        self.by_title = by_title
        self.id_outcome = id_outcome or ("found" if by_id else "not_found")
        self.id_lookups = []
        self.title_searches = []
        self.requests = []

    def get_media_by_tmdb_id(self, tmdb_id, media_type):
        self.id_lookups.append((tmdb_id, media_type))
        return self.by_id

    def lookup_media_by_tmdb_id(self, tmdb_id, media_type):
        self.id_lookups.append((tmdb_id, media_type))
        return self.id_outcome, self.by_id

    def search_media(self, title, media_type, year=None):
        self.title_searches.append((title, media_type, year))
        return self.by_title

    def get_media_status(self, media_id, media_type):
        return False, False, 0

    def request_media(self, media_id, media_type, is_4k=False, requester_user_id=None):
        self.requests.append(media_id)
        return "success"

    def request_tv_series(self, media_id, number_of_seasons, is_4k=False, requester_user_id=None):
        self.requests.append(media_id)
        return "success"


@pytest.fixture
def seerr_env(monkeypatch):
    saved = []
    trakt_calls = []
    monkeypatch.setattr(main, "check_cancellation_requested", lambda *_a, **_k: False)
    monkeypatch.setattr(main, "should_sync_item", lambda *_a, **_k: True)
    monkeypatch.setattr(main, "save_sync_result", lambda *a, **_k: saved.append(a))
    monkeypatch.setattr(blocklist, "is_blocked", lambda *_a, **_k: False)
    monkeypatch.setattr(trakt, "search_trakt_by_title",
                        lambda *a, **_k: trakt_calls.append(a))
    monkeypatch.setattr(trakt, "search_trakt_by_imdb_id",
                        lambda *a, **_k: trakt_calls.append(a))
    return saved, trakt_calls


def pm_item(**extra):
    item = {"title": "Wake Up Dead Man: A Knives Out Mystery", "media_type": "movie",
            "year": 2025, "_source_list_type": "letterboxd", "_source_list_id": "a/b"}
    item.update(extra)
    return item


@pytest.mark.usefixtures("seerr_env")
def test_letterboxd_id_hit_requests_by_id():
    seerr = FakeSeerr(by_id={"id": 812583, "mediaType": "movie"})
    result = main.process_media_item(pm_item(tmdb_id="812583", id_source="letterboxd"),
                                     seerr, dry_run=False, list_type="letterboxd", list_id="a/b")
    assert result["status"] == "requested"
    assert seerr.id_lookups == [(812583, "movie")]
    assert seerr.title_searches == []
    assert seerr.requests == [812583]


def test_letterboxd_id_miss_skips_title_fallback(seerr_env, caplog):
    saved, trakt_calls = seerr_env
    seerr = FakeSeerr(by_id=None, by_title={"id": 999, "mediaType": "movie"})
    with caplog.at_level(logging.WARNING):
        result = main.process_media_item(pm_item(tmdb_id="812583", id_source="letterboxd"),
                                         seerr, dry_run=False, list_type="letterboxd", list_id="a/b")
    assert result["status"] == "not_found"
    assert seerr.title_searches == []
    assert trakt_calls == []
    assert seerr.requests == []
    assert saved == []
    assert any("812583" in r.getMessage() and "letterboxd" in r.getMessage().lower()
               for r in caplog.records if r.levelno == logging.WARNING)


def test_item_without_id_keeps_title_path(seerr_env):
    _, trakt_calls = seerr_env
    seerr = FakeSeerr(by_id=None, by_title={"id": 555, "mediaType": "movie"})
    result = main.process_media_item(pm_item(), seerr, dry_run=False,
                                     list_type="letterboxd", list_id="a/b")
    assert result["status"] == "requested"
    assert seerr.id_lookups == []
    assert len(trakt_calls) == 1
    assert len(seerr.title_searches) == 1
    assert seerr.requests == [555]


@pytest.mark.usefixtures("seerr_env")
def test_id_miss_from_other_provider_still_falls_back():
    seerr = FakeSeerr(by_id=None, by_title={"id": 555, "mediaType": "movie"})
    result = main.process_media_item(pm_item(tmdb_id="812583"), seerr, dry_run=False,
                                     list_type="tmdb", list_id="x")
    assert result["status"] == "requested"
    assert len(seerr.title_searches) == 1


# --- fold round 1: parser quoting, resolver robustness, cache policy ----------

def single_quoted(page):
    return page.replace('"', "'")


def test_parser_reads_single_quoted_attributes():
    assert lb.parse_tmdb_from_film_page(single_quoted(fixture("wake-up-dead-man"))) == ("812583", "movie")


def test_parser_refuses_single_quoted_band_of_brothers():
    page = single_quoted(fixture("band-of-brothers"))
    assert "data-tmdb-id='331214'" in page
    assert lb.parse_tmdb_from_film_page(page) is None


def test_parser_refuses_body_id_when_button_unreadable_but_tv_link_present():
    page = fixture("band-of-brothers").replace('data-track-action="TMDB"', 'data-track-action="Other"')
    assert lb.parse_tmdb_from_film_page(page) is None


def test_parser_uses_the_tmdb_button_not_the_first_tmdb_href():
    stray = '<a href="https://www.themoviedb.org/movie/1/">unrelated</a>'
    page = fixture("wake-up-dead-man").replace("<section", stray + "<section", 1)
    assert lb.parse_tmdb_from_film_page(page) == ("812583", "movie")


def test_parser_refuses_non_ascii_digit_id():
    page = SYNTHETIC_NO_LINK_PAGE.replace("812583", "\u00b2")
    assert lb.parse_tmdb_from_film_page(page) is None


def test_any_request_exception_is_retried(monkeypatch):
    http = install_http(monkeypatch, [
        requests.exceptions.ChunkedEncodingError("cut"),
        requests.exceptions.ContentDecodingError("gzip"),
        FakeResponse(200, fixture("wake-up-dead-man")),
    ])
    assert lb.resolve_tmdb("wake-up-dead-man") == ("812583", "movie")
    assert len(http.calls) == 3


def test_unexpected_resolver_error_keeps_the_list(monkeypatch, caplog):
    def broken(slug):
        raise RuntimeError(slug)

    monkeypatch.setattr(lb, "_resolve_tmdb_with_reason", broken)
    items = [lb_item("wake-up-dead-man"), lb_item("other")]
    before = [{**i, "letterboxd_unresolved": lb.UNRESOLVED_FETCH_FAILED} for i in items]
    with caplog.at_level(logging.WARNING):
        lb._attach_tmdb_ids(items)
    assert items == before
    assert any("RuntimeError" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("response", [
    FakeResponse(403, "<html>Just a moment...</html>"),
    FakeResponse(410),
    FakeResponse(200, "<html><body class='challenge'>Just a moment...</body></html>"),
])
def test_no_id_not_cached_for_403_other_4xx_or_challenge_page(monkeypatch, response):
    install_http(monkeypatch, [response])
    assert lb.resolve_tmdb("wake-up-dead-man") is None
    assert "wake-up-dead-man" not in lb._TMDB_CACHE


def test_no_id_cached_for_real_film_page_without_usable_id(monkeypatch):
    install_http(monkeypatch, [FakeResponse(200, fixture("chernobyl"))])
    assert lb.resolve_tmdb("chernobyl") is None
    assert lb._TMDB_CACHE["chernobyl"][1] is None


# --- fold round 1: Overseerr lookup outcome ------------------------------------

@pytest.mark.parametrize(("outcome", "expected"), [
    (FakeResponse(404), "not_found"),
    (FakeResponse(403), "error"),
    (requests.exceptions.Timeout("slow"), "error"),
])
def test_seerr_lookup_outcomes(monkeypatch, outcome, expected):
    class Resp(FakeResponse):
        def raise_for_status(self):
            if self.status_code >= 400:
                raise requests.exceptions.HTTPError(str(self.status_code))

    if isinstance(outcome, FakeResponse):
        outcome = Resp(outcome.status_code)
    monkeypatch.setattr(overseerr_mod.requests, "get", FakeHTTP([outcome, outcome]))
    client = OverseerrClient("http://seerr.invalid", "key")
    assert client.lookup_media_by_tmdb_id(812583, "movie") == (expected, None)
    assert client.get_media_by_tmdb_id(812583, "movie") is None


def test_seerr_lookup_found(monkeypatch):
    class Resp(FakeResponse):
        def raise_for_status(self):
            return None

        def json(self):
            return {"title": "Wake Up Dead Man", "releaseDate": "2025-11-26"}

    monkeypatch.setattr(overseerr_mod.requests, "get", FakeHTTP([Resp(200), Resp(200)]))
    client = OverseerrClient("http://seerr.invalid", "key")
    outcome, media = client.lookup_media_by_tmdb_id(812583, "movie")
    assert outcome == "found"
    assert media["id"] == 812583
    assert client.get_media_by_tmdb_id(812583, "movie")["id"] == 812583


def test_letterboxd_id_lookup_error_is_reported_not_saved(seerr_env):
    saved, trakt_calls = seerr_env
    seerr = FakeSeerr(by_id=None, by_title={"id": 999, "mediaType": "movie"}, id_outcome="error")
    result = main.process_media_item(pm_item(tmdb_id="812583", id_source="letterboxd"),
                                     seerr, dry_run=False, list_type="letterboxd", list_id="a/b")
    assert result["status"] == "error"
    assert saved == []
    assert seerr.title_searches == []
    assert trakt_calls == []


# --- fold round 1: real dedupe and real persistence -----------------------------

def fetch_with(monkeypatch, lists_and_items):
    providers = {}
    for list_type, _list_id, items in lists_and_items:
        providers[list_type] = lambda _list_id, items=items: [dict(i) for i in items]
    monkeypatch.setattr(main, "get_provider", lambda list_type: providers[list_type])
    list_ids = [{"type": t, "id": lid, "user_id": "1"} for t, lid, _ in lists_and_items]
    media, _ = main.fetch_media_from_lists(list_ids)
    return media


TMDB_ITEM = {"title": "Wake Up Dead Man", "media_type": "movie", "year": 2025, "tmdb_id": "812583"}
LB_ITEM = {"title": "Wake Up Dead Man: A Knives Out Mystery", "media_type": "movie", "year": 2025,
           "film_id": "1", "slug": "wake-up-dead-man", "tmdb_id": "812583", "id_source": "letterboxd"}


@pytest.mark.parametrize("order", ["tmdb_first", "letterboxd_first"])
@pytest.mark.usefixtures("seerr_env")
def test_merged_item_keeps_guard_whichever_list_came_first(monkeypatch, order):
    lists = [("tmdb", "t1", [TMDB_ITEM]), ("letterboxd", "u/l", [LB_ITEM])]
    if order == "letterboxd_first":
        lists.reverse()
    media = fetch_with(monkeypatch, lists)
    assert len(media) == 1
    assert len(media[0]["_source_lists"]) == 2
    seerr = FakeSeerr(by_id=None, by_title={"id": 999, "mediaType": "movie"})
    result = main.process_media_item(media[0], seerr, dry_run=False)
    assert result["status"] == "not_found"
    assert seerr.title_searches == []


@pytest.fixture
def temp_db(monkeypatch, tmp_path):
    monkeypatch.setattr(database, "DB_FILE", str(tmp_path / "list_sync.db"))
    database.init_database()
    monkeypatch.setattr(main, "save_sync_result", database.save_sync_result)
    return str(tmp_path / "list_sync.db")


def rows_for_film(db):
    with sqlite3.connect(db) as conn:
        return conn.execute(
            "SELECT id, overseerr_id, tmdb_id, status FROM synced_items "
            "WHERE overseerr_id = 812583 OR tmdb_id = 812583 OR tmdb_id = '812583'").fetchall()


def links_for(db, row_id):
    with sqlite3.connect(db) as conn:
        return conn.execute("SELECT list_type, list_id FROM item_lists WHERE item_id = ?", (row_id,)).fetchall()


# --- a guarded miss writes nothing; a Letterboxd hit reuses the legacy row -------

def table_dump(db):
    with sqlite3.connect(db) as conn:
        return (conn.execute("SELECT * FROM synced_items ORDER BY id").fetchall(),
                conn.execute("SELECT * FROM item_lists ORDER BY id").fetchall(),
                conn.execute("SELECT * FROM list_changes ORDER BY id").fetchall())


def guarded_miss(list_id="a/b"):
    return main.process_media_item(pm_item(tmdb_id="812583", id_source="letterboxd"), FakeSeerr(by_id=None),
                                   dry_run=False, list_type="letterboxd", list_id=list_id)


@pytest.mark.parametrize("legacy_row", [True, False])
@pytest.mark.usefixtures("seerr_env")
def test_guarded_miss_writes_nothing(temp_db, caplog, legacy_row):
    if legacy_row:
        database.save_sync_result("Wake Up Dead Man", "movie", "tt14364480", 812583, "already_available", 2025,
                                  None, "mdblist", "x/y")
    before = table_dump(temp_db)
    assert len(before[0]) == (1 if legacy_row else 0)
    with caplog.at_level(logging.WARNING):
        result = guarded_miss()
    assert result["status"] == "not_found"
    assert table_dump(temp_db) == before
    assert any("812583" in r.getMessage() and "letterboxd:a/b" in r.getMessage()
               for r in caplog.records if r.levelno == logging.WARNING)


def title_path_item():
    return {"title": "Wake Up Dead Man", "media_type": "movie", "year": 2025,
            "_source_list_type": "mdblist", "_source_list_id": "x/y"}


@pytest.mark.usefixtures("seerr_env")
def test_title_path_save_then_letterboxd_hit_shares_one_row(temp_db):
    seerr = FakeSeerr(by_id=None, by_title={"id": 812583, "mediaType": "movie"})
    main.process_media_item(title_path_item(), seerr, dry_run=False)
    hit = FakeSeerr(by_id={"id": 812583, "mediaType": "movie"})
    main.process_media_item(pm_item(tmdb_id="812583", id_source="letterboxd"), hit, dry_run=False,
                            list_type="letterboxd", list_id="a/b")
    rows = rows_for_film(temp_db)
    assert len(rows) == 1
    assert rows[0][1] == 812583
    assert rows[0][2] is None


# --- fold round 2: Letterboxd films never merge into a show -------------------------

TMDB_TV_ITEM = {"title": "Some Show", "media_type": "tv", "year": 2020, "tmdb_id": "812583"}


@pytest.mark.parametrize("order", ["tv_first", "letterboxd_first"])
@pytest.mark.usefixtures("seerr_env")
def test_letterboxd_film_does_not_merge_with_show(monkeypatch, order):
    lists = [("tmdb", "t1", [TMDB_TV_ITEM]), ("letterboxd", "u/l", [LB_ITEM])]
    if order == "letterboxd_first":
        lists.reverse()
    media = fetch_with(monkeypatch, lists)
    assert len(media) == 2
    by_type = {m["media_type"]: m for m in media}
    assert by_type["movie"].get("id_source") == "letterboxd"
    assert by_type["tv"].get("id_source") is None
    assert [len(m["_source_lists"]) for m in media] == [1, 1]
    tv_seerr = FakeSeerr(by_id=None, by_title={"id": 1, "mediaType": "tv"})
    main.process_media_item(by_type["tv"], tv_seerr, dry_run=False)
    assert len(tv_seerr.title_searches) == 1
    lb_seerr = FakeSeerr(by_id=None, by_title={"id": 1, "mediaType": "movie"})
    main.process_media_item(by_type["movie"], lb_seerr, dry_run=False)
    assert lb_seerr.title_searches == []


@pytest.mark.usefixtures("seerr_env")
def test_non_letterboxd_items_with_same_id_still_merge(monkeypatch):
    other_movie = {"title": "Other Name", "media_type": "movie", "year": 2025, "tmdb_id": "812583"}
    media = fetch_with(monkeypatch, [("tmdb", "t1", [TMDB_TV_ITEM]), ("trakt", "k1", [other_movie])])
    assert len(media) == 1
    assert len(media[0]["_source_lists"]) == 2


# --- a Letterboxd id is never a persistence key ------------------------------------

def lb_hit(list_id="b/b"):
    return main.process_media_item(pm_item(tmdb_id="812583", id_source="letterboxd"),
                                   FakeSeerr(by_id={"id": 812583, "mediaType": "movie"}),
                                   dry_run=False, list_type="letterboxd", list_id=list_id)


@pytest.mark.usefixtures("seerr_env")
def test_letterboxd_hit_never_overwrites_other_media_type_row(temp_db):
    database.save_sync_result("Some Show", "tv", None, None, "blocked", 2020, 812583, "tmdb", "a/a")
    tv_before = full_row_by_type(temp_db, "tv")
    assert lb_hit()["status"] == "requested"
    assert full_row_by_type(temp_db, "tv") == tv_before
    assert links_for(temp_db, tv_before[0]) == [("tmdb", "a/a")]
    with sqlite3.connect(temp_db) as conn:
        movie = conn.execute("SELECT id, overseerr_id, tmdb_id FROM synced_items WHERE media_type = 'movie'").fetchall()
    assert len(movie) == 1
    assert movie[0][1:] == (812583, None)
    assert links_for(temp_db, movie[0][0]) == [("letterboxd", "a/b")]


def full_row_by_type(db, media_type):
    with sqlite3.connect(db) as conn:
        return conn.execute("SELECT * FROM synced_items WHERE media_type = ?", (media_type,)).fetchone()


@pytest.mark.usefixtures("seerr_env")
def test_blocked_letterboxd_film_persists_like_main_title_path(monkeypatch, temp_db):
    monkeypatch.setattr(blocklist, "is_blocked", lambda *_a, **_k: True)
    calls = []

    def recording_save(*args, **kwargs):
        calls.append(args)
        return database.save_sync_result(*args, **kwargs)

    monkeypatch.setattr(main, "save_sync_result", recording_save)

    def run_and_read(item, seerr):
        calls.clear()
        with sqlite3.connect(temp_db) as conn:
            conn.execute("DELETE FROM item_lists")
            conn.execute("DELETE FROM synced_items")
        result = main.process_media_item(item, seerr, dry_run=False, list_type="letterboxd", list_id="b/b")
        with sqlite3.connect(temp_db) as conn:
            row = conn.execute("SELECT title, media_type, year, imdb_id, tmdb_id, overseerr_id, status "
                               "FROM synced_items").fetchall()
        return result["status"], list(calls), row

    lb = run_and_read(pm_item(tmdb_id="812583", id_source="letterboxd"),
                      FakeSeerr(by_id={"id": 812583, "mediaType": "movie"}))
    title_path = run_and_read(pm_item(), FakeSeerr(by_id=None, by_title={"id": 812583, "mediaType": "movie"}))
    assert lb == title_path
    assert lb[0] == "blocked"
    assert lb[1] == [("Wake Up Dead Man: A Knives Out Mystery", "movie", None, None, "blocked", 2025, 812583,
                      "letterboxd", "a/b")]


# --- unresolved Letterboxd items are never title-matched ---------------------------

LB_UNRESOLVED = {"title": "The Plot Against America", "media_type": "movie", "year": 2020,
                 "film_id": "9", "slug": "the-plot-against-america"}
MDBLIST_TV = {"title": "The Plot Against America", "media_type": "tv", "year": 2020}
MDBLIST_MOVIE = {"title": "The Plot Against America", "media_type": "movie", "year": 2020}


def unresolved_via_provider(monkeypatch, outcomes):
    install_http(monkeypatch, outcomes)
    items = [dict(LB_UNRESOLVED)]
    lb._attach_tmdb_ids(items)
    return items[0]


@pytest.mark.parametrize(("outcomes", "reason"), [
    ([FakeResponse(200, "<html><body class='film' data-tmdb-type='movie' data-tmdb-id=''>"
                        "<a href='https://www.themoviedb.org/tv/1/' data-track-action='TMDB'>TMDB</a></body></html>")],
     "no TMDB id on the Letterboxd film page"),
    ([FakeResponse(503)] * 4, "could not be fetched"),
])
@pytest.mark.usefixtures("seerr_env")
def test_unresolved_letterboxd_item_is_skipped_not_title_matched(monkeypatch, temp_db, caplog, outcomes, reason):
    item = unresolved_via_provider(monkeypatch, outcomes)
    item.update({"_source_list_type": "letterboxd", "_source_list_id": "u/watchlist"})
    seerr = FakeSeerr(by_id=None, by_title={"id": 999, "mediaType": "movie"})
    before = table_dump(temp_db)
    with caplog.at_level(logging.WARNING):
        result = main.process_media_item(item, seerr, dry_run=False)
    assert result["status"] == "not_found"
    assert seerr.title_searches == []
    assert seerr.requests == []
    assert table_dump(temp_db) == before
    assert any(reason in r.getMessage() and "the-plot-against-america" in r.getMessage()
               and "letterboxd:u/watchlist" in r.getMessage() for r in caplog.records if r.levelno == logging.WARNING)


@pytest.mark.parametrize("other", [MDBLIST_TV, MDBLIST_MOVIE])
@pytest.mark.parametrize("order", ["mdblist_first", "letterboxd_first"])
@pytest.mark.usefixtures("seerr_env")
def test_unresolved_letterboxd_item_does_not_swallow_other_provider_entry(monkeypatch, order, other):
    lb_entry = dict(LB_UNRESOLVED, letterboxd_unresolved=lb.UNRESOLVED_NO_ID)
    lists = [("mdblist", "m/l", [other]), ("letterboxd", "u/watchlist", [lb_entry])]
    if order == "letterboxd_first":
        lists.reverse()
    media = fetch_with(monkeypatch, lists)
    assert len(media) == 2
    lb_item_ = next(m for m in media if m.get("letterboxd_unresolved"))
    mdb_item = next(m for m in media if not m.get("letterboxd_unresolved"))
    assert [s_["type"] for s_ in mdb_item["_source_lists"]] == ["mdblist"]
    mdb_seerr = FakeSeerr(by_id=None, by_title={"id": 555, "mediaType": other["media_type"]})
    assert main.process_media_item(mdb_item, mdb_seerr, dry_run=False)["status"] == "requested"
    assert len(mdb_seerr.title_searches) == 1
    lb_seerr = FakeSeerr(by_id=None, by_title={"id": 999, "mediaType": "movie"})
    assert main.process_media_item(lb_item_, lb_seerr, dry_run=False)["status"] == "not_found"
    assert lb_seerr.title_searches == []


def test_watchlist_unresolved_items_carry_the_marker(monkeypatch):
    attrs = {"data-item-name": "Trust (2018)", "data-film-id": "5", "data-item-slug": "trust"}
    sb = FakeSB([], [FakeElement({}, child=FakeElement(attrs))])
    monkeypatch.setattr(lb, "SB", sb)
    install_http(monkeypatch, [FakeResponse(200, fixture("chernobyl"))])
    items = lb.fetch_letterboxd_list("someone/watchlist")
    assert items[0]["letterboxd_unresolved"] == lb.UNRESOLVED_NO_ID
    assert "tmdb_id" not in items[0]
