"""Loads the settings file and explains any mistakes before a run starts."""
import difflib
import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import soupsieve

Config = dict[str, Any]
KNOWN = {
    "": ("name", "user_agent", "sitemap", "profile_url", "entity", "id_column", "politeness", "required", "fields",
         "links", "children", "photos"),
    "field": ("css", "attr", "type"),
    "link": ("css", "id_column"),
    "children": ("endpoint", "items", "next", "fields", "max_pages"),
    "child field": ("path", "type"),
    "photos": ("css", "attrs"),
    "politeness": ("requests_per_second", "workers", "retries", "timeout", "backoff", "max_wait", "max_file_mb"),
}
ADDED_COLUMNS = ("source_url", "last_modified", "last_scraped")
FIELD_TYPES = ("text", "number", "phone", "email", "url")


class ConfigError(Exception):
    """The settings file has mistakes. The message lists every one found."""


def load_config(path: str | Path) -> Config:
    try:
        config = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigError(f"There is no settings file at {path}") from None
    except json.JSONDecodeError as error:
        raise ConfigError(f"{path} isn't valid JSON: {error.msg} on line {error.lineno}") from None
    check_config(config)
    return config


def check_config(config: Any) -> None:
    """Raise ConfigError listing everything wrong, so mistakes can be fixed in one go."""
    if not isinstance(config, dict):
        raise ConfigError("The settings must be a JSON object, starting with {")
    problems: list[str] = []

    def spelling(where: str, kind: str, value: dict[str, Any]) -> None:
        for key in value:
            if key not in KNOWN[kind] and not key.startswith("_"):  # _comment and similar are fine
                close = difflib.get_close_matches(key, KNOWN[kind], 1)
                problems.append(f"{where}'{key}' isn't a setting" + (f", did you mean {close[0]}?" if close else ""))

    def section(name: str) -> dict[str, Any]:
        value = config.get(name, {})
        if isinstance(value, dict):
            return value
        problems.append(f"{name}: should be a group of settings in {{ }}")
        return {}

    def rule(where: str, kind: str, value: Any, needs: tuple[str, ...]) -> dict[str, Any]:
        if not isinstance(value, dict):
            problems.append(f"{where}: should be a group of settings in {{ }}")
            return {}
        spelling(f"{where}: ", kind, value)
        problems.extend(f"{where}: {key} is missing" for key in needs if not value.get(key))
        if value.get("type") not in (None, *FIELD_TYPES):
            problems.append(f"{where}: type '{value['type']}' isn't one of {', '.join(FIELD_TYPES)}")
        if "css" in needs and value.get("css"):
            try:
                soupsieve.compile(value["css"])
            except (soupsieve.SelectorSyntaxError, TypeError):
                problems.append(f"{where}: '{value['css']}' isn't a valid CSS selector")
        return value

    spelling("", "", config)
    for key in ("name", "user_agent", "sitemap", "profile_url"):
        if not isinstance(config.get(key), str) or not config[key].strip():
            problems.append(f"{key}: is missing")
    if isinstance(config.get("sitemap"), str) and config["sitemap"].strip():
        address = urlsplit(config["sitemap"])
        if address.scheme not in ("http", "https") or not address.netloc:
            problems.append("sitemap: should be a full address starting with http:// or https://")
    if isinstance(config.get("profile_url"), str) and config["profile_url"].strip():
        try:
            if "id" not in re.compile(config["profile_url"]).groupindex:
                problems.append("profile_url: needs a part named id, for example /studios/(?P<id>[^/]+)$")
        except re.error as error:
            problems.append(f"profile_url: isn't a valid pattern ({error})")

    id_column = config.get("id_column", "profile_id")
    fields = section("fields")
    if not fields:
        problems.append("fields: needs at least one column")
    for name, value in fields.items():
        rule(f"fields.{name}", "field", value, ("css",))
    required = config.get("required", [])
    if not isinstance(required, list):
        problems.append("required: should be a list in [ ]")
    else:
        problems.extend(f"required: '{name}' isn't one of the fields" for name in required if name not in fields)
    problems.extend(f"fields: {name} is a column the scraper adds itself, so choose another name"
                    for name in (*ADDED_COLUMNS, id_column) if name in fields)
    main = str(config.get("entity", "profiles"))
    links, children = section("links"), section("children")
    tables = [main, *links, *(f"{main}_{name}" for name in links), *children, "photo_manifest"]
    for name in dict.fromkeys(tables):
        if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
            problems.append(f"{name}: table names can only have letters, numbers, - and _")
        if [other.lower() for other in tables].count(name.lower()) > 1:
            problems.append(f"{name}: two tables have this name")
    for name, value in links.items():
        rule(f"links.{name}", "link", value, ("css", "id_column"))
    for name, value in children.items():
        where = f"children.{name}"
        value = rule(where, "children", value, ("endpoint", "items", "fields"))
        if value.get("endpoint") and "{id}" not in str(value["endpoint"]):
            problems.append(f"{where}: endpoint needs {{id}} where the profile's id goes")
        most = value.get("max_pages", 1)
        if isinstance(most, bool) or not isinstance(most, int) or most < 1:
            problems.append(f"{where}: max_pages should be a whole number, 1 or more")
        if isinstance(value.get("fields"), dict):
            for column, field in value["fields"].items():
                rule(f"{where}.fields.{column}", "child field", field, ("path",))
                if column == id_column:
                    problems.append(f"{where}.fields: {column} is already the profile's own id column")
    if config.get("photos") is not None:
        attrs = rule("photos", "photos", config["photos"], ("css", "attrs")).get("attrs")
        if attrs and not (isinstance(attrs, list) and all(isinstance(name, str) for name in attrs)):
            problems.append('photos: attrs should be a list, like ["data-src", "src"]')

    politeness = section("politeness")
    spelling("politeness: ", "politeness", politeness)
    for key, value in politeness.items():
        if key not in KNOWN["politeness"]:
            continue
        lowest = 1 if key in ("workers", "timeout", "max_file_mb") else 0
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value < lowest:
            problems.append(f"politeness.{key}: should be a number, {lowest} or more")
        elif key in ("workers", "retries") and not isinstance(value, int):
            problems.append(f"politeness.{key}: should be a whole number")
    if problems:
        raise ConfigError("The settings need fixing:\n" + "\n".join(f"  {problem}" for problem in problems))
