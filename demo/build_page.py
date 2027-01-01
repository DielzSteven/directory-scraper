"""Build the demo page from a finished run: python demo/build_page.py OUTPUT FIRST_REPORT.json SECOND_REPORT.json"""
import base64
import csv
import io
import json
import re
import sys
from pathlib import Path

from PIL import Image

from demo_site import Directory

HERE = Path(__file__).resolve().parent
DOCS = HERE.parent / "docs"
SAMPLE = 40


def main(output, first, second):
    output = Path(output)
    first, second = (json.loads(Path(p).read_text(encoding="utf-8")) for p in (first, second))
    full = {name: json.loads((output / "json" / f"{name}.json").read_text(encoding="utf-8"))
            for name in first["entities"]}
    # An even spread of studios, each with a few photos and classes to look at.
    photos, classes = {}, {}
    for row in full["photo_manifest"]:
        photos.setdefault(row["studio_id"], []).append(row)
    for row in full["classes"]:
        classes.setdefault(row["studio_id"], []).append(row)
    site = Directory(first["profiles"]["in_sitemap"])
    good = [s for s in full["studios"] if s["studio_id"] in site.studios and 3 <= len(photos.get(s["studio_id"], [])) <= 6
            and 2 <= len(classes.get(s["studio_id"], [])) <= 6]
    good = good or [s for s in full["studios"] if s["studio_id"] in site.studios]  # small runs have less to show
    if not good:
        sys.exit("That run collected no studios, so there is nothing to show.")
    chosen = good[:: max(1, len(good) // SAMPLE)][:SAMPLE]
    ids = {s["studio_id"] for s in chosen}
    tables = {}
    for name, rows in full.items():
        kept = [dict(r) for r in rows if name == "crafts" or r["studio_id"] in ids]
        for row in kept:
            for key, value in row.items():  # the practice site ran on this computer, so show a neutral address
                if isinstance(value, str):
                    row[key] = value.replace("http://127.0.0.1:8800", "https://directory.example")
        with open(output / "csv" / f"{name}.csv", encoding="utf-8-sig", newline="") as handle:
            columns = next(csv.reader(handle))  # an empty table still has its headings
        tables[name] = {"cols": columns, "rows": kept}

    pictures = {}
    for row in tables["photo_manifest"]["rows"]:
        small = io.BytesIO()
        with Image.open(output / row["file"]) as image:
            image.resize((240, 180)).save(small, "JPEG", quality=72)
        pictures[row["file"]] = "data:image/jpeg;base64," + base64.b64encode(small.getvalue()).decode()

    prices = {}
    for i in ids:
        page = 1
        while page:
            answer = json.loads(site.classes(site.studios[i], page))
            prices.update({c["id"]: c["price"]["text"] for c in answer["results"]})
            page = page + 1 if answer["next"] else 0
    phones = {i: re.search(r'href="tel:[^"]*">([^<]*)<', site.profile(site.studios[i]).decode())[1] for i in ids}
    start = max(chosen, key=lambda s: (s["country"] == "Ghana", len(photos.get(s["studio_id"], [])) in (3, 6),
                                       len(classes.get(s["studio_id"], [])) <= 5))["studio_id"]
    for report in (first, second):
        report.pop("problems")
    data = json.dumps({"first": first, "second": second, "tables": tables, "photos": pictures, "prices": prices, "phones": phones,
                       "start": start}, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    DOCS.mkdir(exist_ok=True)
    page = (HERE / "page_template.html").read_text(encoding="utf-8").replace("__DATA__", data)
    (DOCS / "index.html").write_text(page, encoding="utf-8")
    print(f"docs/index.html: {len(page) / 1e6:.1f} MB, {len(chosen)} studios")


if __name__ == "__main__":
    main(*sys.argv[1:4])
