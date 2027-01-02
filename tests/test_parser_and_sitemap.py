import gzip
import json

import pytest
from conftest import address, go

from directory_scraper.fetcher import Fetcher, FetchError
from directory_scraper.parser import convert, fetch_children, parse_profile, to_number
from directory_scraper.sitemap import read_sitemap


@pytest.mark.parametrize("text, number", [
    ("4.5 out of 5", 4.5), ("4.5/5", 4.5), ("Room for 12 (max 16)", 12), ("12.50 - per person", 12.5), ("10-20", 10),
    ("Price - 45", 45), ("-$5.50", -5.5), ("from €1.250,00 a day", 1250), ("1\u202f250,50 €", 1250.5), ("CHF 1'250.00", 1250),
    ("1.2.3", None), ("5.", 5), (True, None), (False, None), ("3 500 reviews", 3500)])
def test_numbers_inside_other_text(text, number):
    assert to_number(text) == number


@pytest.mark.parametrize("text, kind, expected", [
    ("mailto:Sales@Example.com?subject=Hi", "email", "sales@example.com"), ("MAILTO:a@b.com", "email", "a@b.com"),
    ("tel:+44 20 7946 0000", "phone", "+442079460000"), ("tel:0044-20;ext=5", "phone", "+4420"),
    ("a\x00b\x0cc \ud800", None, "ab c")])
def test_awkward_contact_details(text, kind, expected):
    assert convert(text, kind) == expected


@pytest.mark.parametrize("href, expected", [
    ("", None), ("#", None), ("#top", None), ("?tab=2", None), ("/studios/me", None), ("mailto:a@b.c", None),
    ("javascript:void(0)", None), ("/crafts/pottery", "pottery"), ("/crafts/pottery/", "pottery"),
    ("/crafts/pottery?ref=1", "pottery"), ("/crafts/pottery#about", "pottery")])
def test_only_real_links_become_rows(href, expected):
    config = {"fields": {}, "links": {"crafts": {"css": "a", "id_column": "craft_id"}}}
    html = f'<a href="{href}">Pottery</a><a>no address</a>'.encode()
    _, links, _ = parse_profile(html, "https://example.com/studios/me", config)
    assert [item["id"] for item in links["crafts"]] == ([expected] if expected else [])


def test_ids_are_escaped_in_json_addresses():
    asked = []

    class Once:
        def get(self, url):
            asked.append(url)
            return type("Page", (), {"content": b'{"results": []}'})
    rule = {"endpoint": "/api/{id}/classes", "items": "results", "fields": {"id": {"path": "id"}}}
    for profile_id in ("a/../b?x", "caf%C3%A9"):
        fetch_children(Once(), "https://example.com/", profile_id, {"children": {"classes": rule}})
    assert asked == ["https://example.com/api/a%2F..%2Fb%3Fx/classes", "https://example.com/api/caf%C3%A9/classes"]


def test_endless_paging_is_given_up():
    class Endless:
        calls = 0

        def get(self, url):
            self.calls += 1
            body = json.dumps({"results": [], "next": f"?page={self.calls + 1}"}).encode()
            return type("Page", (), {"content": body})
    fetcher = Endless()
    rule = {"endpoint": "/api/{id}", "items": "results", "next": "next", "max_pages": 5, "fields": {"id": {"path": "id"}}}
    with pytest.raises(FetchError, match="5 pages"):
        fetch_children(fetcher, "https://example.com/", "a", {"children": {"classes": rule}})
    assert fetcher.calls == 5


def test_zip_bomb_sitemap_is_refused(start, tmp_path, monkeypatch):
    monkeypatch.setattr("directory_scraper.sitemap.MAX_SITEMAP_BYTES", 1_000_000)
    site, config, _ = start(studios=2, faults=False)
    site.overrides["/sitemap.xml"] = lambda: (gzip.compress(b" " * 50_000_000), "application/gzip", 200)
    with pytest.raises(FetchError, match="too large"):
        go(config, tmp_path)


def test_one_missing_sitemap_part_does_not_lose_the_rest(start, tmp_path):
    directory, config, _ = start(studios=1500, faults=False)
    config["children"], config["photos"] = {}, None
    go(config, tmp_path)
    directory.overrides["/sitemap-studios-2.xml.gz"] = lambda: (b"gone", "text/plain", 404)
    report = go(config, tmp_path)
    assert report["profiles"]["in_sitemap"] == 1000 and not report["profiles"]["all_accounted_for"]
    assert report["changes"]["removed"] == 0 and "sitemap-studios-2" in report["warning"]


def sitemap_index(*addresses):
    parts = "".join(f"<sitemap><loc>{address}</loc></sitemap>" for address in addresses)
    return f"<sitemapindex>{parts}</sitemapindex>".encode()


@pytest.mark.parametrize("part, reason", [
    ("{host}/sorry.xml", "root element is <html>"), ("http://[example.com/a.xml", "invalid URL"),
    ("ftp://example.com/a.xml", "not an http")])
def test_an_unusable_sitemap_part_is_reported_and_the_rest_is_read(start, part, reason):
    site, _, server = start(studios=2, faults=False)
    host = address(server)
    part = part.format(host=host)
    site.overrides["/index.xml"] = lambda: (sitemap_index(part, f"{host}/good.xml"), "application/xml", 200)
    site.overrides["/sorry.xml"] = lambda: (b"<html><body>Back soon</body></html>", "text/html", 200)
    site.overrides["/good.xml"] = lambda: (b"<urlset><url><loc>https://example.com/a</loc></url></urlset>",
                                           "application/xml", 200)
    failed = []
    assert read_sitemap(Fetcher("x", per_second=0), f"{host}/index.xml", failed) == {"https://example.com/a": ""}
    assert len(failed) == 1 and failed[0].startswith(part) and reason in failed[0]


def test_sitemap_indexes_nested_too_deep_are_reported(start):
    site, _, server = start(studios=2, faults=False)
    host = address(server)
    for n in range(8):
        body = sitemap_index(f"{host}/level-{n + 1}.xml")
        site.overrides[f"/level-{n}.xml"] = lambda body=body: (body, "application/xml", 200)
    failed = []
    assert read_sitemap(Fetcher("x", per_second=0), f"{host}/level-0.xml", failed) == {}
    assert len(failed) == 1 and "nested" in failed[0]


def test_a_page_listed_twice_keeps_its_newest_date(start):
    site, _, server = start(studios=2, faults=False)
    dates = ("<lastmod>2027-01-01</lastmod>", "<lastmod>2027-01-02</lastmod>", "")
    listing = "".join(f"<url><loc>https://example.com/a</loc>{date}</url>" for date in dates)
    site.overrides["/twice.xml"] = lambda: (f"<urlset>{listing}</urlset>".encode(), "application/xml", 200)
    pages = read_sitemap(Fetcher("x", per_second=0), address(server) + "/twice.xml")
    assert pages == {"https://example.com/a": "2027-01-02"}


def test_two_addresses_with_one_id_are_reported(start, tmp_path):
    directory, config, _ = start(studios=3, faults=False)
    slugs, host = list(directory.studios), config["sitemap"].removesuffix("/sitemap.xml")
    listing = "".join(f"<url><loc>{host}/studios/{s}</loc></url>" for s in slugs)
    listing += f"<url><loc>{host}/studios/{slugs[0]}/</loc></url><url><loc>{host}/old/studios/{slugs[1]}</loc></url>"
    directory.overrides["/sitemap.xml"] = lambda: (f"<urlset>{listing}</urlset>".encode(), "application/xml", 200)
    report = go(config, tmp_path)
    assert report["profiles"]["collected"] == 3
    assert "1 address" in report["warning"]  # the trailing slash is the same page, so it isn't counted
