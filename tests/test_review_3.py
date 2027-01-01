import csv
import gzip
import json
import time

import pytest
from openpyxl import load_workbook

from directory_scraper.config import ConfigError, check_config
from directory_scraper.export import safe_cell
from directory_scraper.fetcher import BlockedError, Fetcher, FetchError
from directory_scraper.parser import convert, fetch_children, to_number
from directory_scraper.pipeline import Run, safe_name

CHALLENGE = (b"<title>Just a moment...</title>", "text/html", 403)


def go(config, out, **options):
    return Run(config, out, log=lambda *_: None, **options).go()


def read(path):
    with open(path, encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def address(server):
    return f"http://127.0.0.1:{server.server_address[1]}"


# ---- being blocked, and stopping ----

def test_human_check_on_robots_stops_the_run(start, tmp_path):
    photos, _, photo_server = start(studios=2)
    photos.overrides["/robots.txt"] = lambda: CHALLENGE
    directory, config, _ = start(studios=20, faults=False)
    page = directory.profile
    directory.profile = lambda s: page(s).replace(b'data-src="/media', f'data-src="{address(photo_server)}/media'.encode())
    report = go(config, tmp_path)
    assert report["outcome"] == "stopped" and "allow your IP" in report["warning"]


def test_a_working_site_does_not_hide_blocks_on_another(start):
    good, _, good_server = start(studios=2, faults=False)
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


def test_stopping_does_not_wait_for_sleeping_workers(start, tmp_path):
    _, config, _ = start(studios=3)
    config["politeness"].update(backoff=60, requests_per_second=0)
    directory = start(studios=3, faults=False)
    directory[0].overrides["/busy"] = lambda: (b"Busy", "text/plain", 503)
    run = Run(config, tmp_path, workers=2, log=lambda *_: None)

    def work(row):
        if row == 0:
            run.fetcher.get(address(directory[2]) + "/busy")
        time.sleep(0.5)
        raise BlockedError("blocked")
    failed, began = [], time.monotonic()
    run._each([0, 1], work, lambda row, e: failed.append(row), "rows")
    assert time.monotonic() - began < 5
    assert failed == [] and run.blocked == "blocked"  # the sleeping one is left for the next run


# ---- robots.txt ----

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


# ---- limits on size ----

def test_oversized_answers_are_refused(start):
    site, _, server = start(studios=2, faults=False)
    site.overrides["/big"] = lambda: (b"x" * 3_000_000, "text/plain", 200)
    with pytest.raises(FetchError, match="larger than"):
        Fetcher("x", per_second=0, max_bytes=1_000_000).get(address(server) + "/big")


def test_zip_bomb_sitemap_is_refused(start, tmp_path, monkeypatch):
    monkeypatch.setattr("directory_scraper.sitemap.MAX_SITEMAP_BYTES", 1_000_000)
    site, config, _ = start(studios=2, faults=False)
    site.overrides["/sitemap.xml"] = lambda: (gzip.compress(b" " * 50_000_000), "application/gzip", 200)
    with pytest.raises(FetchError, match="too large"):
        go(config, tmp_path)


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


# ---- keeping the records straight ----

def test_one_bad_folder_does_not_undo_the_other_copies(start, tmp_path, monkeypatch):
    directory, config, _ = start(studios=6, faults=False)
    page, picture = directory.profile, directory.photo(next(iter(directory.studios.values())), 1)
    directory.profile = lambda s: page(s).replace(f"/media/{s['slug']}/1.jpg".encode(), b"/shared.jpg")
    directory.overrides["/shared.jpg"] = lambda: (picture, "image/jpeg", 200)
    unlucky = sorted(directory.studios)[3]
    (tmp_path / "photos").mkdir()
    (tmp_path / "photos" / unlucky).write_text("a file where the folder should go")
    report = go(config, tmp_path)
    shared = [p for p in report["problems"] if p["url"].endswith("/shared.jpg")]
    assert [p["profile_id"] for p in shared] == [unlucky]


def test_failed_updates_keep_the_old_copy_and_the_report_says_so(start, tmp_path):
    directory, config, _ = start(studios=10, faults=False)
    go(config, tmp_path)
    first = next(iter(directory.studios.values()))
    first["lastmod"], first["dead"] = "2027-01-01", True
    report = go(config, tmp_path)
    assert report["profiles"]["failed"] == 1 and report["profiles"]["older_copies"] == 1
    assert len(read(tmp_path / "csv" / "studios.csv")) == report["profiles"]["collected"] + 1
    assert "earlier run" in (tmp_path / "report.html").read_text(encoding="utf-8")


def test_a_profile_that_comes_back_counts_as_added(start, tmp_path):
    directory, config, _ = start(studios=20, faults=False)
    go(config, tmp_path)
    slug, studio = directory.studios.popitem()
    assert go(config, tmp_path)["changes"]["removed"] == 1
    directory.studios[slug] = studio
    assert go(config, tmp_path)["changes"] == {"added": 1, "changed": 0, "removed": 0}


def test_two_addresses_with_one_id_are_reported(start, tmp_path):
    directory, config, _ = start(studios=3, faults=False)
    slugs, host = list(directory.studios), config["sitemap"].removesuffix("/sitemap.xml")
    listing = "".join(f"<url><loc>{host}/studios/{s}</loc></url>" for s in slugs)
    listing += f"<url><loc>{host}/studios/{slugs[0]}/</loc></url><url><loc>{host}/old/studios/{slugs[1]}</loc></url>"
    directory.overrides["/sitemap.xml"] = lambda: (f"<urlset>{listing}</urlset>".encode(), "application/xml", 200)
    report = go(config, tmp_path)
    assert report["profiles"]["collected"] == 3
    assert "1 address" in report["warning"]  # the trailing slash is the same page, so it isn't counted


def test_different_ids_never_share_a_folder():
    ids = ["a/b", "a_b", "A_b", "x" * 120, "x" * 121, "con", "a b"]
    assert len({safe_name(i).lower() for i in ids}) == len(ids)
    assert safe_name("copper-kiln-12") == "copper-kiln-12"


def test_one_missing_sitemap_part_does_not_lose_the_rest(start, tmp_path):
    directory, config, _ = start(studios=1500, faults=False)
    config["children"], config["photos"] = {}, None
    go(config, tmp_path)
    directory.overrides["/sitemap-studios-2.xml.gz"] = lambda: (b"gone", "text/plain", 404)
    report = go(config, tmp_path)
    assert report["profiles"]["in_sitemap"] == 1000 and not report["profiles"]["all_accounted_for"]
    assert report["changes"]["removed"] == 0 and "sitemap-studios-2" in report["warning"]


# ---- reading values ----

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


# ---- files ----

def test_failures_file_is_safe_for_excel(start, tmp_path, monkeypatch):
    _, config, _ = start(studios=8)
    monkeypatch.setattr(Run, "profile", lambda self, row: (_ for _ in ()).throw(FetchError("=cmd é")))
    go(config, tmp_path)
    assert (tmp_path / "failures.csv").read_bytes().startswith(b"\xef\xbb\xbf")
    assert {row["error"] for row in read(tmp_path / "failures.csv")} == {"'=cmd é"}
    assert safe_cell(" =1+1") == "' =1+1" and safe_cell("|cmd") == "'|cmd" and safe_cell("-4.5") == "-4.5"


def test_odd_text_does_not_break_the_workbook(start, tmp_path):
    directory, config, _ = start(studios=3, faults=False)
    config["children"]["classes"]["fields"]["title"]["path"] = "title"
    classes = directory.classes

    def odd(studio, page):
        data = json.loads(classes(studio, page))
        for row in data["results"]:
            row["title"] = "bell\x07 \ud800" + "x" * 40_000
        return json.dumps(data).encode()
    directory.classes = odd
    for studio in directory.studios.values():
        studio["classes"] = 1
    go(config, tmp_path)
    sheet = load_workbook(tmp_path / "directory.xlsx")["classes"]
    assert len(sheet["C2"].value) <= 32_767 and sheet["C2"].value.startswith("bell")


def test_a_workbook_problem_still_leaves_csv_and_report(start, tmp_path):
    _, config, _ = start(studios=3, faults=False)
    (tmp_path / "directory.xlsx").mkdir()  # can't be replaced, as when it is open in Excel on Windows
    report = go(config, tmp_path)
    assert "Excel" in report["warning"] and len(read(tmp_path / "csv" / "studios.csv")) == 3


def test_rows_that_do_not_fit_in_excel_are_mentioned(start, tmp_path, monkeypatch):
    monkeypatch.setattr("directory_scraper.export.EXCEL_ROW_LIMIT", 5)
    _, config, _ = start(studios=10, faults=False)
    report = go(config, tmp_path)
    assert "studios" in report["warning"] and len(read(tmp_path / "csv" / "studios.csv")) == 10


def test_long_sheet_names_stay_different(start, tmp_path):
    _, config, _ = start(studios=3, faults=False)
    config["entity"] = "a_really_long_name_for_the_profiles"
    go(config, tmp_path)
    assert len(load_workbook(tmp_path / "directory.xlsx").sheetnames) == 5


def test_report_shows_refusals(start, tmp_path):
    _, config, _ = start(studios=3, faults=False)
    config["children"]["classes"]["endpoint"] = "/account/{id}"
    go(config, tmp_path)
    assert "Not allowed by robots.txt" in (tmp_path / "report.html").read_text(encoding="utf-8")


# ---- settings ----

@pytest.mark.parametrize("change, hint", [
    (lambda c: c["photos"].update(attrs="src"), "attrs"),
    (lambda c: c["children"]["classes"].update(fields={}), "fields"),
    (lambda c: c.update(photo={}), "did you mean photos"),
    (lambda c: c["politeness"].update(workres=8), "did you mean workers"),
    (lambda c: c["fields"]["name"].update(atr="x"), "did you mean attr"),
    (lambda c: c["fields"].update(source_url={"css": "a"}), "source_url"),
    (lambda c: c["fields"].update(studio_id={"css": "a"}), "studio_id"),
    (lambda c: c["children"]["classes"]["fields"].update(studio_id={"path": "x"}), "studio_id"),
    (lambda c: c.update(entity="crafts"), "crafts"),
    (lambda c: c["links"].update({"a/b": {"css": "a", "id_column": "x"}}), "a/b"),
])
def test_more_mistakes_in_the_settings(start, change, hint):
    _, config, _ = start(studios=2)
    change(config)
    with pytest.raises(ConfigError, match=hint):
        check_config(config)


def test_negative_rate_is_refused(monkeypatch, capsys):
    from directory_scraper import __main__
    monkeypatch.setattr("sys.argv", ["x", "config.demo.json", "--rate", "-1"])
    with pytest.raises(SystemExit):
        __main__.main()
    assert "--rate" in capsys.readouterr().err


def test_demo_page_has_a_price_for_every_class(start, tmp_path, monkeypatch):
    import build_page
    directory, config, _ = start(studios=3, faults=False)
    for studio in directory.studios.values():
        studio["classes"] = 13
    go(config, tmp_path)
    monkeypatch.setattr(build_page, "Directory", lambda *_: directory)
    monkeypatch.setattr(build_page, "DOCS", tmp_path / "docs")
    build_page.main(tmp_path, tmp_path / "report.json", tmp_path / "report.json")
    page = (tmp_path / "docs" / "index.html").read_text(encoding="utf-8")
    data = json.loads(page.split('id="data">')[1].split("</script>")[0])
    assert len(data["prices"]) == len(data["tables"]["classes"]["rows"]) == 39


def test_files_are_closed_afterwards(start, tmp_path):
    _, config, _ = start(studios=2)
    run = Run(config, tmp_path, log=lambda *_: None)
    run.go()
    with pytest.raises(Exception, match="closed"):
        run.store.rows("SELECT 1")
