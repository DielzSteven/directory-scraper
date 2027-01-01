import csv
import json
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

from openpyxl import load_workbook

from conftest import ROOT
from directory_scraper.parser import to_number
from directory_scraper.pipeline import Run


def quiet(*_):
    pass


def read(out, name):
    with open(Path(out) / "csv" / f"{name}.csv", encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def go(config, out, **options):
    return Run(config, out, log=quiet, **options).go()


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
    directory, config, _ = start(studios=250)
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
    done = subprocess.run(command, cwd=ROOT, capture_output=True, text=True)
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
