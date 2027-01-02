import json
import sqlite3
import subprocess
import sys
import threading
import time
import tracemalloc
from collections import Counter

import pytest
from conftest import CHALLENGE, ROOT, address, go, quiet, read
from openpyxl import load_workbook

from directory_scraper.fetcher import BlockedError
from directory_scraper.parser import to_number
from directory_scraper.pipeline import Run, safe_name


def test_every_value_matches_the_site(start, tmp_path):
    directory, config, _ = start(studios=250, faults=False)
    report = go(config, tmp_path)
    assert report["profiles"]["all_accounted_for"] and not report["problems"]

    studios = {row["studio_id"]: row for row in read(tmp_path, "studios")}
    assert studios.keys() == directory.studios.keys()
    for slug, truth in directory.studios.items():
        row = studios[slug]
        assert (row["name"], row["city"], row["country"]) == (truth["name"], truth["place"][0], truth["place"][1])
        assert float(row["rating"]) == truth["rating"] and int(row["reviews"]) == truth["reviews"]

    links = Counter(row["studio_id"] for row in read(tmp_path, "studios_crafts"))
    assert all(links[slug] == len(truth["crafts"]) for slug, truth in directory.studios.items())

    classes = {row["class_id"]: row for row in read(tmp_path, "classes")}
    truth = {item["id"]: item for s in directory.studios.values() for page in range(1, 4)
             for item in json.loads(directory.classes(s, page))["results"]}
    assert classes.keys() == truth.keys()
    for class_id, item in truth.items():
        # The demo writes two decimals wherever it writes a decimal mark, so this is an independent check.
        digits = "".join(c for c in item["price"]["text"] if c.isdigit())
        plain = int(digits) / (1 if item["price"]["currency"] in ("JPY", "INR") else 100)
        assert float(classes[class_id]["price"]) == plain == to_number(item["price"]["text"])

    photos = read(tmp_path, "photo_manifest")
    assert len(photos) == sum(s["photos"] for s in directory.studios.values())
    for row in photos:
        assert (tmp_path / row["file"]).stat().st_size == int(row["bytes"])
        assert row["studio_id"] in row["file"]


def test_excel_matches_csv(start, tmp_path):
    _, config, _ = start(studios=30)
    report = go(config, tmp_path)
    book = load_workbook(tmp_path / "directory.xlsx", read_only=True)
    assert set(book.sheetnames) == set(report["entities"])
    for name, rows in report["entities"].items():
        assert sum(1 for _ in book[name].rows) == rows + 1 == len(read(tmp_path, name)) + 1


def test_faults_are_retried_and_dead_pages_are_listed(start, tmp_path):
    _, config, _ = start(studios=250)
    report = go(config, tmp_path)
    assert report["requests"]["http_503"] > 0 and report["requests"]["retries"] > 0
    assert report["profiles"] == {"in_sitemap": 250, "collected": 249, "failed": 1, "not_reached": 0, "older_copies": 0,
                                  "all_accounted_for": True}
    assert {(p["kind"], p["error"]) for p in report["problems"]} == {
        ("profile", "HTTP 404"), ("photo", "file is not a readable photo")}


def test_killed_half_way_then_resumed(start, tmp_path):
    directory, config, _ = start(studios=300, faults=False)
    path = tmp_path / "config.json"
    path.write_text(json.dumps(config))
    command = [sys.executable, "-m", "directory_scraper", str(path), "--out", str(tmp_path / "out")]
    first = subprocess.Popen(command, cwd=ROOT, stdout=subprocess.DEVNULL)
    deadline = time.monotonic() + 30
    while sum(k.startswith("/studios/") for k in list(directory.hits)) < 120:
        assert first.poll() is None and time.monotonic() < deadline, "the first run ended too early"
        time.sleep(0.01)
    first.kill()
    first.wait()
    before = Counter(directory.hits)
    done = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stderr
    assert len(read(tmp_path / "out", "studios")) == 300
    pages = {k: v for k, v in directory.hits.items() if k.startswith("/studios/")}
    repeated = sum(v - 1 for v in pages.values())
    assert sum(k.startswith("/studios/") for k in before) < 300, "it was killed too late to prove anything"
    assert repeated <= config["politeness"]["workers"]  # only pages in flight when it died
    assert not list((tmp_path / "out").rglob("*.part"))


def test_update_run_only_collects_what_changed(start, tmp_path):
    old, config, server = start(studios=400, faults=False)
    go(config, tmp_path)
    port = server.server_address[1]
    server.shutdown()
    server.server_close()
    new, _, _ = start(port=port, studios=400, version=2, faults=False)
    report = go(config, tmp_path)

    added = new.studios.keys() - old.studios.keys()
    removed = old.studios.keys() - new.studios.keys()
    changed = {s for s in new.studios.keys() & old.studios.keys()
               if new.studios[s]["reviews"] != old.studios[s]["reviews"]}
    assert added and removed and changed
    assert report["changes"] == {"added": len(added), "changed": len(changed), "removed": len(removed)}
    assert {k.split("/")[2] for k in new.hits if k.startswith("/studios/")} == added | changed
    assert {row["studio_id"] for row in read(tmp_path, "studios")} == new.studios.keys()

    again = go(config, tmp_path)
    assert again["changes"] == {"added": 0, "changed": 0, "removed": 0}
    assert again["requests"]["requests"] <= 4  # just the sitemap files


def test_a_broken_sitemap_does_not_wipe_the_data(start, tmp_path):
    directory, config, _ = start(studios=100, faults=False)
    go(config, tmp_path)
    directory.studios = dict(list(directory.studios.items())[:10])
    report = go(config, tmp_path)
    assert report["changes"]["removed"] == 0 and "Nothing was marked as removed" in report["warning"]
    assert len(read(tmp_path, "studios")) == 100


def test_stops_when_the_site_asks_for_a_human(start, tmp_path):
    directory, config, _ = start(studios=100, faults=False)
    directory.ask_for_human = True
    report = go(config, tmp_path)
    assert report["outcome"] == "stopped" and "allow your IP" in report["warning"]
    assert sum(k.startswith("/studios/") for k in directory.hits) < 20

    directory.ask_for_human = False  # the owner allows the crawler, so the next run picks up from there
    report = go(config, tmp_path)
    assert report["outcome"] == "finished" and report["profiles"]["collected"] == 100


def test_robots_rules_are_followed(start, tmp_path):
    directory, config, _ = start(studios=5, faults=False)
    config["children"]["classes"]["endpoint"] = "/account/{id}"
    report = go(config, tmp_path)
    assert {p["error"] for p in report["problems"]} == {"not allowed by robots.txt"}
    assert not any(k.startswith("/account") for k in directory.hits)


def test_human_check_on_robots_stops_the_run(start, tmp_path):
    photos, _, photo_server = start(studios=2)
    photos.overrides["/robots.txt"] = lambda: CHALLENGE
    directory, config, _ = start(studios=20, faults=False)
    page = directory.profile
    directory.profile = lambda s: page(s).replace(b'data-src="/media', f'data-src="{address(photo_server)}/media'.encode())
    report = go(config, tmp_path)
    assert report["outcome"] == "stopped" and "allow your IP" in report["warning"]


def test_stopping_does_not_wait_for_sleeping_workers(start, tmp_path):
    _, config, _ = start(studios=3)
    config["politeness"].update(backoff=60, requests_per_second=0)
    directory = start(studios=3, faults=False)
    directory[0].overrides["/busy"] = lambda: (b"Busy", "text/plain", 503)
    run = Run(config, tmp_path, workers=2, log=quiet)

    def work(row):
        if row == 0:
            run.fetcher.get(address(directory[2]) + "/busy")
        time.sleep(0.5)
        raise BlockedError("blocked")
    failed, began = [], time.monotonic()
    run._each([0, 1], work, lambda row, e: failed.append(row), "rows")
    assert time.monotonic() - began < 5
    assert failed == [] and run.blocked == "blocked"  # the sleeping one is left for the next run


def test_an_error_while_saving_stops_quickly(start, tmp_path):
    _, config, _ = start(studios=5)
    run = Run(config, tmp_path, workers=2, log=quiet)
    worked = []

    def work(row):
        worked.append(row)
        time.sleep(0.005)
        raise ValueError("bad page")

    def fail(row, error):
        raise sqlite3.OperationalError("disk is full")

    with pytest.raises(sqlite3.OperationalError):
        run._each(list(range(2000)), work, fail, "rows")
    assert len(worked) < 100


def test_large_queues_stay_small_in_memory(start, tmp_path):
    _, config, _ = start(studios=5)
    run = Run(config, tmp_path, workers=4, log=quiet)
    rows, seen, lock = list(range(50_000)), [0], threading.Lock()

    def work(row):
        with lock:
            seen[0] += 1
    tracemalloc.start()
    run._each(rows, work, lambda row, error: None, "rows")
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    assert seen[0] == len(rows)
    assert peak < 5_000_000


def test_files_are_closed_afterwards(start, tmp_path):
    _, config, _ = start(studios=2)
    run = Run(config, tmp_path, log=quiet)
    run.go()
    with pytest.raises(Exception, match="closed"):
        run.store.rows("SELECT 1")


def test_limited_run_after_a_full_run_reports_only_its_own_profiles(start, tmp_path):
    directory, config, _ = start(studios=60)  # studios 7 and 11 are broken on purpose
    full = go(config, tmp_path)
    assert full["problems"]
    report = go(config, tmp_path, limit=5)
    first_five = sorted(directory.studios)[:5]
    assert report["profiles"]["in_sitemap"] == 5
    assert report["photos"]["found"] == sum(directory.studios[s]["photos"] for s in first_five
                                            if not directory.studios[s]["dead"])
    assert report["photos"]["bytes"] < full["photos"]["bytes"]
    assert {p["profile_id"] for p in report["problems"]} <= set(first_five)


def test_limited_run_downloads_only_its_own_photos(start, tmp_path):
    directory, config, _ = start(studios=40, faults=False)
    go(config, tmp_path)
    sqlite3.connect(tmp_path / "state.sqlite").executescript("UPDATE photos SET status='pending'")
    directory.hits.clear()
    go(config, tmp_path, limit=3)
    fetched = {path.split("/")[2] for path in directory.hits if path.startswith("/media/")}
    assert fetched == set(sorted(directory.studios)[:3])


def test_failed_updates_keep_the_old_copy_and_the_report_says_so(start, tmp_path):
    directory, config, _ = start(studios=10, faults=False)
    go(config, tmp_path)
    first = next(iter(directory.studios.values()))
    first["lastmod"], first["dead"] = "2027-01-01", True
    report = go(config, tmp_path)
    assert report["profiles"]["failed"] == 1 and report["profiles"]["older_copies"] == 1
    assert len(read(tmp_path, "studios")) == report["profiles"]["collected"] + 1
    assert "earlier run" in (tmp_path / "report.html").read_text(encoding="utf-8")


def test_a_profile_that_comes_back_counts_as_added(start, tmp_path):
    directory, config, _ = start(studios=20, faults=False)
    go(config, tmp_path)
    slug, studio = directory.studios.popitem()
    assert go(config, tmp_path)["changes"]["removed"] == 1
    directory.studios[slug] = studio
    assert go(config, tmp_path)["changes"] == {"added": 1, "changed": 0, "removed": 0}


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


def test_different_ids_never_share_a_folder():
    ids = ["a/b", "a_b", "A_b", "x" * 120, "x" * 121, "con", "a b"]
    assert len({safe_name(i).lower() for i in ids}) == len(ids)
    assert safe_name("copper-kiln-12") == "copper-kiln-12"
