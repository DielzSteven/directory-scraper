import gzip
import json

import pytest
from conftest import go

from directory_scraper.fetcher import FetchError
from directory_scraper.parser import convert, fetch_children, parse_profile, to_number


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


def test_two_addresses_with_one_id_are_reported(start, tmp_path):
    directory, config, _ = start(studios=3, faults=False)
    slugs, host = list(directory.studios), config["sitemap"].removesuffix("/sitemap.xml")
    listing = "".join(f"<url><loc>{host}/studios/{s}</loc></url>" for s in slugs)
    listing += f"<url><loc>{host}/studios/{slugs[0]}/</loc></url><url><loc>{host}/old/studios/{slugs[1]}</loc></url>"
    directory.overrides["/sitemap.xml"] = lambda: (f"<urlset>{listing}</urlset>".encode(), "application/xml", 200)
    report = go(config, tmp_path)
    assert report["profiles"]["collected"] == 3
    assert "1 address" in report["warning"]  # the trailing slash is the same page, so it isn't counted
