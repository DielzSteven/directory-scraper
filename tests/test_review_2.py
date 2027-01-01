import csv
import threading
import time
from pathlib import Path

import pytest

from directory_scraper.fetcher import Fetcher, FetchError
from directory_scraper.parser import parse_profile
from directory_scraper.pipeline import Run

RULES = b"User-agent: *\nDisallow: /account/\n"


def go(config, out, **options):
    return Run(config, out, log=lambda *_: None, **options).go()


def read(out, name):
    with open(Path(out) / "csv" / f"{name}.csv", encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def address(server):
    return f"http://127.0.0.1:{server.server_address[1]}"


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


def test_robots_requests_are_paced(start):
    _, _, server = start(studios=2, faults=False)
    fetcher = Fetcher("x", per_second=10)
    began = time.monotonic()
    fetcher.get(address(server) + "/sitemap.xml")
    assert time.monotonic() - began >= 0.09
    assert fetcher.counts["requests"] == 2


def test_a_photo_shared_by_many_profiles_is_downloaded_once(start, tmp_path):
    directory, config, _ = start(studios=40, faults=False)
    page, picture = directory.profile, directory.photo(next(iter(directory.studios.values())), 1)
    directory.profile = lambda s: page(s).replace(f"/media/{s['slug']}/1.jpg".encode(), b"/shared.jpg")
    directory.overrides["/shared.jpg"] = lambda: (picture, "image/jpeg", 200)
    go(config, tmp_path, limit=30)
    go(config, tmp_path)  # ten more profiles use it, in a later run
    rows = [row for row in read(tmp_path, "photo_manifest") if row["source_url"].endswith("/shared.jpg")]
    assert len(rows) == 40 == len({row["file"] for row in rows})
    assert all((tmp_path / row["file"]).read_bytes() == picture for row in rows)
    assert directory.hits["/shared.jpg"] == 1


@pytest.mark.parametrize("href, expected", [
    ("", None), ("#", None), ("#top", None), ("?tab=2", None), ("/studios/me", None), ("mailto:a@b.c", None),
    ("javascript:void(0)", None), ("/crafts/pottery", "pottery"), ("/crafts/pottery/", "pottery"),
    ("/crafts/pottery?ref=1", "pottery"), ("/crafts/pottery#about", "pottery")])
def test_only_real_links_become_rows(href, expected):
    config = {"fields": {}, "links": {"crafts": {"css": "a", "id_column": "craft_id"}}}
    html = f'<a href="{href}">Pottery</a><a>no address</a>'.encode()
    _, links, _ = parse_profile(html, "https://example.com/studios/me", config)
    assert [item["id"] for item in links["crafts"]] == ([expected] if expected else [])


def test_text_that_looks_like_a_formula_is_harmless_in_csv(start, tmp_path):
    directory, config, _ = start(studios=3, faults=False)
    for studio, name in zip(directory.studios.values(), ("=1+1", "@SUM(1)", "-Studio-"), strict=True):
        studio["name"] = name
    go(config, tmp_path)
    assert {row["name"] for row in read(tmp_path, "studios")} == {"'=1+1", "'@SUM(1)", "'-Studio-"}
    assert all(row["phone"].startswith("+") for row in read(tmp_path, "studios"))
    assert '"=1+1"' in (tmp_path / "json" / "studios.json").read_text()


def test_every_imported_package_is_declared():
    import ast
    import sys
    root = Path(__file__).resolve().parent.parent
    names = {"bs4": "beautifulsoup4", "PIL": "pillow"}
    declared = {line.split(">=")[0].strip().lower() for line in (root / "requirements.txt").read_text().splitlines()}
    for path in (root / "directory_scraper").glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            found = [a.name for a in node.names] if isinstance(node, ast.Import) else \
                [node.module] if isinstance(node, ast.ImportFrom) and not node.level else []
            for name in {(n or "").split(".")[0] for n in found} - set(sys.stdlib_module_names):
                assert names.get(name, name).lower() in declared, f"{path.name} imports {name}"
