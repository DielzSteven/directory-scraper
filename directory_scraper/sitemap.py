"""Reads XML sitemaps, including sitemap indexes and .gz files."""
import zlib

from lxml import etree

from .fetcher import Fetcher, FetchError

# The sitemap standard allows 50 MB per file. This leaves room, but stops a file built to fill the memory.
MAX_SITEMAP_BYTES = 100_000_000
MAX_DEPTH = 4


def unzip(body: bytes) -> bytes:
    unpacker = zlib.decompressobj(wbits=31)
    try:
        text = unpacker.decompress(body, MAX_SITEMAP_BYTES)
    except zlib.error as error:
        raise FetchError("the .gz file is damaged") from error
    if unpacker.unconsumed_tail:
        raise FetchError("the unzipped file is too large")
    return text


def read_sitemap(fetcher: Fetcher, url: str, failed: list[str] | None = None, _seen: set[str] | None = None,
                 _depth: int = 0) -> dict[str, str]:
    """Return {page address: lastmod or ''} for every page listed.

    If one part of a sitemap index can't be read, the reason is added to `failed` and the rest is still used.
    """
    seen = _seen if _seen is not None else set()
    seen.add(url)
    body = fetcher.get(url).content
    if body[:2] == b"\x1f\x8b":
        body = unzip(body)
    try:
        root = etree.fromstring(body, etree.XMLParser(resolve_entities=False, no_network=True))
    except etree.XMLSyntaxError as error:
        raise FetchError("isn't a valid XML sitemap") from error
    is_index = etree.QName(root).localname == "sitemapindex"

    pages: dict[str, str] = {}
    for item in root:
        if not isinstance(item.tag, str):
            continue
        values = {etree.QName(child).localname: (child.text or "").strip()
                  for child in item if isinstance(child.tag, str)}
        address = values.get("loc")
        if not address:
            continue
        if not is_index:
            pages[address] = values.get("lastmod", "")
        elif address not in seen and _depth < MAX_DEPTH:
            try:
                pages.update(read_sitemap(fetcher, address, failed, seen, _depth + 1))
            except FetchError as error:
                if failed is None:
                    raise
                failed.append(f"{address} ({error})")
    return pages
