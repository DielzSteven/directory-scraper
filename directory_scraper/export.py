"""Writes the collected data as CSV, JSON and one Excel workbook. Tables are joined by id."""
import csv
import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any, TextIO

from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter

from .config import Config
from .store import Store

Row = dict[str, Any]
Tables = dict[str, tuple[list[str], list[Row]]]

EXCEL_ROW_LIMIT = 1_048_576
EXCEL_TEXT_LIMIT = 32_767


def build_tables(store: Store, config: Config) -> Tables:
    """Return {table name: (columns, rows)}."""
    main = config.get("entity", "profiles")
    key = config.get("id_column", "profile_id")
    records: list[Row] = []
    lookups: dict[str, dict[str, Row]] = {}
    joins: dict[str, list[Row]] = {}
    children: dict[str, list[Row]] = {}
    for name in config.get("links", {}):
        lookups[name], joins[name] = {}, []
    for name in config.get("children", {}):
        children[name] = []

    for row in store.rows("SELECT * FROM profiles WHERE data IS NOT NULL AND removed_at IS NULL ORDER BY id"):
        data = json.loads(row["data"])
        records.append({key: row["id"], **data["record"], "source_url": row["url"],
                        "last_modified": row["scraped_lastmod"], "last_scraped": row["last_scraped"]})
        for name, items in data["links"].items():
            for item in items:
                lookups[name][item["id"]] = item
                joins[name].append({key: row["id"], config["links"][name]["id_column"]: item["id"]})
        for name, items in data["children"].items():
            children[name].extend({**item, key: row["id"]} for item in items)

    tables: Tables = {main: ([key, *config["fields"], "source_url", "last_modified", "last_scraped"], records)}
    for name, rule in config.get("links", {}).items():
        tables[name] = ([rule["id_column"], "name", "source_url"],
                        [{rule["id_column"]: i["id"], "name": i["name"], "source_url": i["url"]}
                         for _, i in sorted(lookups[name].items())])
        tables[f"{main}_{name}"] = ([key, rule["id_column"]], joins[name])
    for name, rule in config.get("children", {}).items():
        columns = list(rule["fields"])
        tables[name] = ([columns[0], key, *columns[1:]], children[name])

    first_copy: dict[str, str] = {}
    photos: list[Row] = []
    for row in store.rows("SELECT ph.* FROM photos ph JOIN profiles p ON p.id=ph.profile_id "
                          "WHERE p.removed_at IS NULL AND ph.status='done' ORDER BY ph.profile_id, ph.position"):
        original = first_copy.setdefault(row["sha256"], row["file"])
        photos.append({key: row["profile_id"], "file": row["file"], "position": row["position"],
                       "caption": row["caption"], "width": row["width"], "height": row["height"],
                       "bytes": row["bytes"], "sha256": row["sha256"],
                       "same_as": original if original != row["file"] else None, "source_url": row["url"]})
    if config.get("photos"):
        tables["photo_manifest"] = ([key, "file", "position", "caption", "width", "height", "bytes", "sha256",
                                     "same_as", "source_url"], photos)
    return tables


def replace_file(path: Path, write: Callable[[TextIO], Any], newline: str | None = None) -> None:
    """Write beside the old file, then swap, so a crash never leaves half a file."""
    part = path.with_name(path.name + ".part")
    with open(part, "w", encoding="utf-8", newline=newline) as handle:
        write(handle)
    part.replace(path)


def safe_cell(value: Any) -> Any:
    """Excel runs CSV text like =1+1 as a formula, so mark it as text. Numbers and +233... phones are left alone."""
    if isinstance(value, str) and re.match(r"\s*(?:[=@|]|[+-](?![\d.]+$))", value):
        return "'" + value
    return value


def write_csv(path: Path, columns: list[str], rows: list[Row]) -> None:
    def write(handle: TextIO) -> None:
        handle.write("\ufeff")  # so Excel reads accents correctly
        writer = csv.DictWriter(handle, columns)
        writer.writeheader()
        writer.writerows({column: safe_cell(row.get(column)) for column in columns} for row in rows)
    replace_file(path, write, newline="")


def write_json(path: Path, data: Any) -> None:
    replace_file(path, lambda handle: json.dump(data, handle, ensure_ascii=False, indent=1))


def sheet_name(name: str, used: set[str]) -> str:
    """Excel allows 31 characters, and no two sheets with the same name."""
    short, number = name[:31], 2
    while short.lower() in used:
        short, number = f"{name[:28]}~{number}", number + 1
    used.add(short.lower())
    return short


def excel_value(value: Any) -> Any:
    return ILLEGAL_CHARACTERS_RE.sub("", value)[:EXCEL_TEXT_LIMIT] if isinstance(value, str) else value


def write_workbook(path: Path, tables: Tables) -> None:
    book = Workbook(write_only=True)
    bold = Font(bold=True)
    used: set[str] = set()
    for name, (columns, rows) in tables.items():
        sheet = book.create_sheet(sheet_name(name, used))
        sheet.freeze_panes = "A2"
        for index, column in enumerate(columns, 1):
            width = 44 if column.endswith("url") or column in ("description", "caption", "file") else 20
            sheet.column_dimensions[get_column_letter(index)].width = width
        head = []
        for column in columns:
            cell = WriteOnlyCell(sheet, column)
            cell.font = bold
            head.append(cell)
        sheet.append(head)
        for row in rows[:EXCEL_ROW_LIMIT - 1]:
            cells = []
            for column in columns:
                cell = WriteOnlyCell(sheet, excel_value(row.get(column)))
                if isinstance(row.get(column), str):
                    cell.data_type = "s"  # text from a website must never run as a formula
                cells.append(cell)
            sheet.append(cells)
    part = path.with_name(path.name + ".part")
    book.save(part)
    part.replace(path)


def export_all(store: Store, config: Config, out: Path) -> tuple[dict[str, int], list[str]]:
    """Write every file. Returns the row counts, and anything the person should know."""
    tables = build_tables(store, config)
    for folder in ("csv", "json"):
        (out / folder).mkdir(exist_ok=True)
    for name, (columns, rows) in tables.items():
        write_csv(out / "csv" / f"{name}.csv", columns, rows)
        write_json(out / "json" / f"{name}.json", rows)
    counts = {name: len(rows) for name, (_, rows) in tables.items()}
    notes = [f"{name} has {count:,} rows, more than Excel can hold, so directory.xlsx is missing the last ones. "
             "The CSV and JSON files have them all." for name, count in counts.items() if count >= EXCEL_ROW_LIMIT]
    try:
        write_workbook(out / "directory.xlsx", tables)
    except OSError as error:
        notes.append(f"The Excel file couldn't be saved ({error.strerror}). If it's open, close it and run again. "
                     "The CSV and JSON files are complete.")
    return counts, notes
