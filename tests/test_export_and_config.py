import ast
import json
import subprocess
import sys

import build_page
import pytest
from conftest import ROOT, go, read, read_csv
from openpyxl import load_workbook

from directory_scraper import __main__
from directory_scraper.config import ConfigError, check_config
from directory_scraper.export import safe_cell
from directory_scraper.fetcher import FetchError
from directory_scraper.pipeline import Run


def test_text_that_looks_like_a_formula_is_harmless_in_csv(start, tmp_path):
    directory, config, _ = start(studios=3, faults=False)
    for studio, name in zip(directory.studios.values(), ("=1+1", "@SUM(1)", "-Studio-"), strict=True):
        studio["name"] = name
    go(config, tmp_path)
    assert {row["name"] for row in read(tmp_path, "studios")} == {"'=1+1", "'@SUM(1)", "'-Studio-"}
    assert all(row["phone"].startswith("+") for row in read(tmp_path, "studios"))
    assert '"=1+1"' in (tmp_path / "json" / "studios.json").read_text()


def test_failures_file_is_safe_for_excel(start, tmp_path, monkeypatch):
    _, config, _ = start(studios=8)
    monkeypatch.setattr(Run, "profile", lambda self, row: (_ for _ in ()).throw(FetchError("=cmd é")))
    go(config, tmp_path)
    assert (tmp_path / "failures.csv").read_bytes().startswith(b"\xef\xbb\xbf")
    assert {row["error"] for row in read_csv(tmp_path / "failures.csv")} == {"'=cmd é"}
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
    assert "Excel" in report["warning"] and len(read(tmp_path, "studios")) == 3


def test_rows_that_do_not_fit_in_excel_are_mentioned(start, tmp_path, monkeypatch):
    monkeypatch.setattr("directory_scraper.export.EXCEL_ROW_LIMIT", 5)
    _, config, _ = start(studios=10, faults=False)
    report = go(config, tmp_path)
    assert "studios" in report["warning"] and len(read(tmp_path, "studios")) == 10


def test_long_sheet_names_stay_different(start, tmp_path):
    _, config, _ = start(studios=3, faults=False)
    config["entity"] = "a_really_long_name_for_the_profiles"
    go(config, tmp_path)
    assert len(load_workbook(tmp_path / "directory.xlsx").sheetnames) == 5


def test_tables_wider_than_26_columns(start, tmp_path):
    _, config, _ = start(studios=3, faults=False)
    config["fields"].update({f"extra_{n}": {"css": "h1"} for n in range(30)})
    assert go(config, tmp_path)["profiles"]["collected"] == 3


def test_report_shows_refusals(start, tmp_path):
    _, config, _ = start(studios=3, faults=False)
    config["children"]["classes"]["endpoint"] = "/account/{id}"
    go(config, tmp_path)
    assert "Not allowed by robots.txt" in (tmp_path / "report.html").read_text(encoding="utf-8")


@pytest.mark.parametrize("photos, classes", [(1, 3), (0, 0)])
def test_demo_page_builds_from_a_sparse_run(start, tmp_path, monkeypatch, photos, classes):
    directory, config, _ = start(studios=3, faults=False)
    for studio in directory.studios.values():
        studio["photos"], studio["classes"] = photos, classes
    go(config, tmp_path / "out")
    monkeypatch.setattr(build_page, "Directory", lambda *_: directory)
    monkeypatch.setattr(build_page, "DOCS", tmp_path / "docs", raising=False)
    report = tmp_path / "out" / "report.json"
    build_page.main(tmp_path / "out", report, report)
    assert (tmp_path / "docs" / "index.html").stat().st_size > 1000


def test_demo_page_has_a_price_for_every_class(start, tmp_path, monkeypatch):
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
                          cwd=ROOT, capture_output=True, text=True, check=False)
    assert done.returncode not in (0, 2) and hint in done.stderr and "Traceback" not in done.stderr
    assert not directory.hits and not (tmp_path / "out").exists()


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
def test_check_config_names_the_setting_that_is_wrong(start, change, hint):
    _, config, _ = start(studios=2)
    change(config)
    with pytest.raises(ConfigError, match=hint):
        check_config(config)


@pytest.mark.parametrize("text", [None, "{not json"])
def test_missing_or_broken_settings_file(tmp_path, text):
    path = tmp_path / "config.json"
    if text:
        path.write_text(text)
    done = subprocess.run([sys.executable, "-m", "directory_scraper", str(path)], cwd=ROOT,
                          capture_output=True, text=True, check=False)
    assert done.returncode == 1 and "config.json" in done.stderr and "Traceback" not in done.stderr


def test_negative_rate_is_refused(monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["x", "config.demo.json", "--rate", "-1"])
    with pytest.raises(SystemExit):
        __main__.main()
    assert "--rate" in capsys.readouterr().err


def test_every_imported_package_is_declared():
    names = {"bs4": "beautifulsoup4", "PIL": "pillow"}
    declared = {line.split(">=")[0].strip().lower() for line in (ROOT / "requirements.txt").read_text().splitlines()}
    for path in (ROOT / "directory_scraper").glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            found = [a.name for a in node.names] if isinstance(node, ast.Import) else \
                [node.module] if isinstance(node, ast.ImportFrom) and not node.level else []
            for name in {(n or "").split(".")[0] for n in found} - set(sys.stdlib_module_names):
                assert names.get(name, name).lower() in declared, f"{path.name} imports {name}"
