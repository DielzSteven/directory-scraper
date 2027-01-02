import threading
import time

import pytest
from conftest import CHALLENGE, address

from directory_scraper.fetcher import BlockedError, Fetcher, FetchError

RULES = b"User-agent: *\nDisallow: /account/\n"


def test_robots_is_read_once_even_when_every_worker_asks_together(start):
    directory, _, server = start(studios=2)

    def slow():
        time.sleep(0.1)
        return RULES, "text/plain", 200
    directory.overrides["/robots.txt"] = slow
    fetcher, answers = Fetcher("x", per_second=0), []
    threads = [threading.Thread(target=lambda: answers.append(fetcher.allowed(address(server) + "/account/1")))
               for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert answers == [False] * 8
    assert directory.hits["/robots.txt"] == 1


def test_robots_is_retried_when_the_site_is_busy(start):
    directory, _, server = start(studios=2)
    replies = [(b"Busy", "text/plain", 503), (b"Busy", "text/plain", 503), (RULES, "text/plain", 200)]
    directory.overrides["/robots.txt"] = lambda: replies.pop(0)
    fetcher = Fetcher("x", per_second=0, backoff=0.01)
    assert not fetcher.allowed(address(server) + "/account/1")


def test_nothing_is_fetched_when_robots_cannot_be_read(start):
    directory, _, server = start(studios=2)
    directory.overrides["/robots.txt"] = lambda: (b"Busy", "text/plain", 503)
    directory.overrides["/account/1"] = lambda: (b"private", "text/plain", 200)
    fetcher = Fetcher("x", per_second=0, backoff=0.01, retries=2)
    for _ in range(5):
        with pytest.raises(FetchError, match="robots.txt"):
            fetcher.get(address(server) + "/account/1")
    assert directory.hits["/account/1"] == 0
    assert directory.hits["/robots.txt"] == 3  # tried properly once, then remembered


def test_a_site_without_robots_is_allowed(start):
    directory, _, server = start(studios=2)
    directory.overrides["/robots.txt"] = lambda: (b"Not found", "text/plain", 404)
    assert Fetcher("x", per_second=0).allowed(address(server) + "/anything")


def test_redirects_cannot_lead_past_robots(start):
    site, _, server = start(studios=2, faults=False)
    site.overrides["/account/1"] = lambda: (b"private", "text/plain", 200)
    site.redirects = {"/go": "/account/1", "/fine": "/sitemap.xml", "/loop": "/loop"}
    fetcher = Fetcher("x", per_second=0)
    with pytest.raises(FetchError, match="robots.txt"):
        fetcher.get(address(server) + "/go")
    assert site.hits["/account/1"] == 0
    assert b"sitemapindex" in fetcher.get(address(server) + "/fine").content
    with pytest.raises(FetchError, match="redirect"):
        fetcher.get(address(server) + "/loop")


@pytest.mark.parametrize("location", ["/robots.txt", "", "ftp://example.com/robots.txt", "http://[example.com/"])
def test_robots_that_redirects_nowhere_useful_is_not_read_as_allow_all(start, location):
    site, _, server = start(studios=2, faults=False)
    site.overrides["/account/1"] = lambda: (b"private", "text/plain", 200)
    site.redirects = {"/robots.txt": location}
    fetcher = Fetcher("x", per_second=0)
    with pytest.raises(FetchError, match="could not read robots.txt"):
        fetcher.get(address(server) + "/account/1")
    assert site.hits["/account/1"] == 0 and fetcher.counts["retries"] == 0


def test_robots_rules_still_apply_after_a_byte_order_mark(start):
    site, _, server = start(studios=2, faults=False)
    site.overrides["/robots.txt"] = lambda: (b"\xef\xbb\xbf" + RULES, "text/plain", 200)
    assert not Fetcher("x", per_second=0).allowed(address(server) + "/account/1")


@pytest.mark.parametrize("location, reason", [
    ("", "without a Location"), ("ftp://example.com/a", "not an http"), ("http://[example.com/", "invalid URL")])
def test_a_redirect_that_cannot_be_followed_is_an_error(start, location, reason):
    site, _, server = start(studios=2, faults=False)
    site.redirects = {"/go": location}
    with pytest.raises(FetchError, match=reason):
        Fetcher("x", per_second=0).get(address(server) + "/go")


@pytest.mark.parametrize("url", ["/studios/a", "ftp://example.com/a", "http:///a", "http://[example.com/",
                                 "http://127.0.0.1:99999/"])
def test_unusable_urls_fail_without_retries(url):
    fetcher = Fetcher("x", per_second=0)
    with pytest.raises(FetchError, match="URL"):
        fetcher.get(url)
    assert fetcher.counts["retries"] == 0


def test_robots_requests_are_paced(start):
    _, _, server = start(studios=2, faults=False)
    fetcher = Fetcher("x", per_second=10)
    began = time.monotonic()
    fetcher.get(address(server) + "/sitemap.xml")
    assert time.monotonic() - began >= 0.09
    assert fetcher.counts["requests"] == 2


def test_crawl_delay_applies_to_its_own_site_and_can_be_a_fraction(start):
    slow, _, slow_server = start(studios=2, faults=False)
    _, _, quick_server = start(studios=2, faults=False)
    slow.overrides["/robots.txt"] = lambda: (b"User-agent: *\nCrawl-delay: 0.3\n", "text/plain", 200)
    fetcher = Fetcher("x", per_second=0)
    fetcher.get(address(slow_server) + "/sitemap.xml")
    began = time.monotonic()
    for _ in range(3):
        fetcher.get(address(quick_server) + "/sitemap.xml")
    assert time.monotonic() - began < 0.25
    began = time.monotonic()
    for _ in range(3):
        fetcher.get(address(slow_server) + "/sitemap.xml")
    assert time.monotonic() - began > 0.55


def test_a_working_site_does_not_hide_blocks_on_another(start):
    _, _, good_server = start(studios=2, faults=False)
    bad, _, bad_server = start(studios=2, faults=False)
    bad.overrides["/x"] = lambda: CHALLENGE
    fetcher = Fetcher("x", per_second=0)
    with pytest.raises(BlockedError):
        for _ in range(10):
            fetcher.get(address(good_server) + "/sitemap.xml")
            with pytest.raises(FetchError):
                fetcher.get(address(bad_server) + "/x")


def test_blocks_that_come_and_go_still_stop_it(start):
    site, _, server = start(studios=2, faults=False)
    site.overrides["/x"] = lambda: CHALLENGE
    fetcher = Fetcher("x", per_second=0)
    with pytest.raises(BlockedError):
        for _ in range(60):
            fetcher.get(address(server) + "/sitemap.xml")
            with pytest.raises(FetchError):
                fetcher.get(address(server) + "/x")


def test_oversized_answers_are_refused(start):
    site, _, server = start(studios=2, faults=False)
    site.overrides["/big"] = lambda: (b"x" * 3_000_000, "text/plain", 200)
    with pytest.raises(FetchError, match="larger than"):
        Fetcher("x", per_second=0, max_bytes=1_000_000).get(address(server) + "/big")
