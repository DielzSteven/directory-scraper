"""Reads XML sitemaps, including sitemap indexes and .gz files."""
import gzip

from lxml import etree

from .fetcher import Fetcher


def read_sitemap(fetcher: Fetcher, url: str, _seen: set[str] | None = None) -> dict[str, str]:
    """Return {page address: lastmod or ''} for every page the sitemap lists."""
    seen = _seen if _seen is not None else set()
    if url in seen:
        return {}
    seen.add(url)

    body = fetcher.get(url).content
    if body[:2] == b"\x1f\x8b":
        body = gzip.decompress(body)
    root = etree.fromstring(body, etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=True))
    kind = etree.QName(root).localname

    pages: dict[str, str] = {}
    for item in root:
        if not isinstance(item.tag, str):
            continue
        values = {etree.QName(child).localname: (child.text or "").strip()
                  for child in item if isinstance(child.tag, str)}
        address = values.get("loc")
        if not address:
            continue
        if kind == "sitemapindex":
            pages.update(read_sitemap(fetcher, address, seen))
        else:
            pages[address] = values.get("lastmod", "")
    return pages
