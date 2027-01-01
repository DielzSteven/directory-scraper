import json
import sqlite3
import subprocess
import sys
import threading
import time
import tracemalloc
from pathlib import Path

import pytest

from conftest import ROOT, demo
from directory_scraper.pipeline import Run


def go(config, out, **options):
    return Run(config, out, log=lambda *_: None, **options).go()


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


def test_an_error_while_saving_stops_quickly(start, tmp_path):
    _, config, _ = start(studios=5)
    run = Run(config, tmp_path, workers=2, log=lambda *_: None)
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
    run = Run(config, tmp_path, workers=4, log=lambda *_: None)
    rows, seen, lock = list(range(50_000)), [0], threading.Lock()

    def work(row):
        with lock:
            seen[0] += 1
    tracemalloc.start()
    run._each(rows, work, lambda row, error: None, "rows")
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    print(f"peak {peak / 1e6:.1f} MB")
    assert seen[0] == len(rows)
    assert peak < 5_000_000


@pytest.mark.parametrize("change, hint", [
    (lambda c: c.update(profile_url="/studios/([a-z0-9-]+)$"), "(?P<id>"),
    (lambda c: c.update(profile_url="/studios/(?P<id>[a-z"), "profile_url"),
    (lambda c: c.pop("sitemap"), "sitemap"),
    (lambda c: c.update(sitemap="example.com/sitemap.xml"), "http"),
    (lambda c: c["fields"]["name"].update(css="h1[["), "fields.name"),
    (lambda c: c["fields"]["rating"].update(type="nubmer"), "nubmer"),
    (lambda c: c["required"].append("tilte"), "tilte"),
    (lambda c: c["links"]["crafts"].pop("id_column"), "links.crafts"),
    (lambda c: c["children"]["classes"].update(endpoint="/api/classes"), "{id}"),
    (lambda c: c["politeness"].update(workers=0), "workers"),
])
def test_mistakes_in_the_settings_are_explained_before_anything_runs(start, tmp_path, change, hint):
    directory, config, _ = start(studios=5)
    change(config)
    path = tmp_path / "config.json"
    path.write_text(json.dumps(config))
    done = subprocess.run([sys.executable, "-m", "directory_scraper", str(path), "--out", str(tmp_path / "out")],
                          cwd=ROOT, capture_output=True, text=True)
    assert done.returncode not in (0, 2) and hint in done.stderr and "Traceback" not in done.stderr
    assert not directory.hits and not (tmp_path / "out").exists()


@pytest.mark.parametrize("text", [None, "{not json"])
def test_missing_or_broken_settings_file(tmp_path, text):
    path = tmp_path / "config.json"
    if text:
        path.write_text(text)
    done = subprocess.run([sys.executable, "-m", "directory_scraper", str(path)], cwd=ROOT,
                          capture_output=True, text=True)
    assert done.returncode == 1 and "config.json" in done.stderr and "Traceback" not in done.stderr


@pytest.mark.parametrize("photos, classes", [(1, 3), (0, 0)])
def test_demo_page_builds_from_a_sparse_run(start, tmp_path, monkeypatch, photos, classes):
    import build_page
    directory, config, _ = start(studios=3, faults=False)
    for studio in directory.studios.values():
        studio["photos"], studio["classes"] = photos, classes
    go(config, tmp_path / "out")
    monkeypatch.setattr(build_page, "Directory", lambda *_: directory)
    monkeypatch.setattr(build_page, "DOCS", tmp_path / "docs", raising=False)
    report = tmp_path / "out" / "report.json"
    build_page.main(tmp_path / "out", report, report)
    assert (tmp_path / "docs" / "index.html").stat().st_size > 1000


def test_tables_wider_than_26_columns(start, tmp_path):
    _, config, _ = start(studios=3, faults=False)
    config["fields"].update({f"extra_{n}": {"css": "h1"} for n in range(30)})
    assert go(config, tmp_path)["profiles"]["collected"] == 3
