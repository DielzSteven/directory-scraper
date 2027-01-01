"""Loads the settings file and explains any mistakes before a run starts."""
import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import soupsieve

Config = dict[str, Any]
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

    def section(name: str) -> dict[str, Any]:
        value = config.get(name, {})
        if isinstance(value, dict):
            return value
        problems.append(f"{name}: should be a group of settings in {{ }}")
        return {}

    def rule(where: str, value: Any, needs: tuple[str, ...]) -> dict[str, Any]:
        if not isinstance(value, dict):
            problems.append(f"{where}: should be a group of settings in {{ }}")
            return {}
        problems.extend(f"{where}: {key} is missing" for key in needs if not value.get(key))
        if value.get("type") not in (None, *FIELD_TYPES):
            problems.append(f"{where}: type '{value['type']}' isn't one of {', '.join(FIELD_TYPES)}")
        if "css" in needs and value.get("css"):
            try:
                soupsieve.compile(value["css"])
            except (soupsieve.SelectorSyntaxError, TypeError):
                problems.append(f"{where}: '{value['css']}' isn't a valid CSS selector")
        return value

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

    fields = section("fields")
    if not fields:
        problems.append("fields: needs at least one column")
    for name, value in fields.items():
        rule(f"fields.{name}", value, ("css",))
    required = config.get("required", [])
    if not isinstance(required, list):
        problems.append("required: should be a list in [ ]")
    else:
        problems.extend(f"required: '{name}' isn't one of the fields" for name in required if name not in fields)
    for name, value in section("links").items():
        rule(f"links.{name}", value, ("css", "id_column"))
    for name, value in section("children").items():
        where = f"children.{name}"
        value = rule(where, value, ("endpoint", "items", "fields"))
        if value.get("endpoint") and "{id}" not in str(value["endpoint"]):
            problems.append(f"{where}: endpoint needs {{id}} where the profile's id goes")
        if isinstance(value.get("fields"), dict):
            for column, field in value["fields"].items():
                rule(f"{where}.fields.{column}", field, ("path",))
    if config.get("photos") is not None:
        rule("photos", config["photos"], ("css", "attrs"))

    for key, value in section("politeness").items():
        lowest = 1 if key == "workers" else 0
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value < lowest:
            problems.append(f"politeness.{key}: should be a number, {lowest} or more")
        elif key in ("workers", "retries") and not isinstance(value, int):
            problems.append(f"politeness.{key}: should be a whole number")
    if problems:
        raise ConfigError("The settings need fixing:\n" + "\n".join(f"  {problem}" for problem in problems))
