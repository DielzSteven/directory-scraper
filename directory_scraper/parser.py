"""Turns a page into clean fields, using the selectors in the config file."""
import json
import re
from typing import Any
from urllib.parse import quote, unquote, urljoin, urlsplit

from bs4 import BeautifulSoup

from .config import Config
from .fetcher import Fetcher, FetchError

MAX_PAGES = 200


# Invisible control characters and broken half-characters, which no file format wants.
UNPRINTABLE = re.compile("[\x00-\x08\x0e-\x1f\x7f\ud800-\udfff]")
SPACE = "[ \u00a0\u2009\u202f'\u2019]"  # used between thousands in many countries
NUMBER = re.compile(
    r"(?:(?P<minus>(?<![\w.,])[-\u2212])(?=[^\w\s]?[.,]?\d)[^\w\s.,]?)?"
    rf"(?P<number>\d{{1,3}}(?:{SPACE}\d{{3}})+(?!\d)(?:[.,]\d+)?|\d[\d.,]*|(?<!\w)[.,]\d+)")


def clean_text(value: Any) -> str:
    return re.sub(r"\s+", " ", UNPRINTABLE.sub("", str(value))).strip()


def to_number(value: Any) -> int | float | None:
    """The first number in the text. '€1.250,50', '1,250.50' and '1 250' are all understood."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return value
    found = NUMBER.search(str(value))
    if not found:
        return None
    text = re.sub(SPACE, "", found["number"]).rstrip(".,")
    last_dot, last_comma = text.rfind("."), text.rfind(",")
    if last_dot >= 0 and last_comma >= 0:
        thousands = "," if last_dot > last_comma else "."
        text = text.replace(thousands, "").replace(",", ".")
    elif last_comma >= 0 or last_dot >= 0:
        mark = "," if last_comma >= 0 else "."
        first, *rest = text.split(mark)
        # 1,250 and 1,25,000 are thousands marks. 12,5 is a decimal mark. 1.2.3 isn't a number.
        if len(rest) > 1:
            if not (1 <= len(first) <= 3 and len(rest[-1]) == 3 and all(len(part) in (2, 3) for part in rest)):
                return None
            text = text.replace(mark, "")
        elif len(rest[0]) == 3 and 1 <= len(first) <= 3 and first != "0":
            text = text.replace(mark, "")
        else:
            text = text.replace(mark, ".")
    try:
        number = float(text) * (-1 if found["minus"] else 1)
    except ValueError:
        return None
    return int(number) if number.is_integer() else number


def convert(value: Any, kind: str | None) -> Any:
    if value is None:
        return None
    if kind == "number":
        return to_number(value)
    text = clean_text(value)
    if kind == "phone":
        text = re.sub(r"(?i)^tel:", "", text).split(";")[0].strip()
        digits = re.sub(r"\D", "", text)
        return ("+" if text.startswith(("+", "00")) else "") + re.sub(r"^00", "", digits) if digits else None
    if kind == "email":
        return unquote(re.sub(r"(?i)^mailto:", "", text).split("?")[0]).strip().lower() or None
    return text or None


def pick(soup: BeautifulSoup, rule: dict[str, Any], base_url: str) -> Any:
    node = soup.select_one(rule["css"])
    if node is None:
        return None
    value: Any = node.get(rule["attr"]) if rule.get("attr") else node.get_text(" ")
    if value and rule.get("type") == "url":
        return urljoin(base_url, value.strip())
    return convert(value, rule.get("type"))


def last_part(url: str) -> str:
    return urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1]


def link_address(href: Any, page_url: str) -> str | None:
    """The full address of a link, or None if it only points back at the same page or isn't a web page."""
    address = urlsplit(urljoin(page_url, str(href or "").strip()))
    page = urlsplit(page_url)
    if address.scheme not in ("http", "https") or not address.path.strip("/"):
        return None
    if (address.netloc, address.path.rstrip("/")) == (page.netloc, page.path.rstrip("/")):
        return None
    return address._replace(fragment="").geturl()


def dig(data: Any, path: str) -> Any:
    for key in path.split("."):
        data = data.get(key) if isinstance(data, dict) else None
    return data


def parse_profile(html: bytes, url: str, config: Config) -> tuple[dict[str, Any], dict[str, list], list[dict[str, str]]]:
    """Return the profile's own fields, the things it links to, and its photo addresses."""
    soup = BeautifulSoup(html, "lxml")
    record = {name: pick(soup, rule, url) for name, rule in config["fields"].items()}

    links = {}
    for entity, rule in config.get("links", {}).items():
        found: dict[str, dict[str, str]] = {}
        for node in soup.select(rule["css"]):
            address = link_address(node.get("href"), url)
            if address is None:
                continue
            found[last_part(address)] = {"id": last_part(address), "name": clean_text(node.get_text(" ")),
                                         "url": address}
        links[entity] = list(found.values())

    photos: dict[str, str] = {}
    rule = config.get("photos")
    if rule:
        for node in soup.select(rule["css"]):
            photo = next((str(node[name]) for name in rule["attrs"] if node.get(name)), None)
            if photo and not photo.startswith("data:"):
                photos.setdefault(urljoin(url, photo), clean_text(node.get("alt", "")))
    return record, links, [{"url": address, "caption": text} for address, text in photos.items()]


def fetch_children(fetcher: Fetcher, url: str, profile_id: str, config: Config) -> dict[str, list[dict[str, Any]]]:
    """Collect the parts a browser loads afterwards, by reading the same JSON the page asks for."""
    children = {}
    for entity, rule in config.get("children", {}).items():
        rows: list[dict[str, Any]] = []
        seen: set[str] = set()
        address: str | None = urljoin(url, rule["endpoint"].replace("{id}", quote(unquote(profile_id), safe="")))
        limit = rule.get("max_pages", MAX_PAGES)
        while address and address not in seen:
            if len(seen) >= limit:
                raise FetchError(f"{entity} go on for more than {limit} pages")
            seen.add(address)
            data = json.loads(fetcher.get(address).content)
            for item in dig(data, rule["items"]) or []:
                rows.append({name: convert(dig(item, field["path"]), field.get("type"))
                             for name, field in rule["fields"].items()})
            following = dig(data, rule["next"]) if rule.get("next") else None
            address = urljoin(address, following) if following else None
        children[entity] = rows
    return children
