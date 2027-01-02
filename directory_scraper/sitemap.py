"""XML sitemap reader. Handles sitemap indexes and .gz files."""
import zlib

from lxml import etree

from .fetcher import Fetcher, FetchError

# The spec caps a sitemap at 50 MB uncompressed. Twice that is generous and still stops a gzip bomb.
MAX_SITEMAP_BYTES = 100_000_000
MAX_DEPTH = 4


def unzip(body: bytes) -> bytes:
    unpacker = zlib.decompressobj(wbits=31)
    try:
        text = unpacker.decompress(body, MAX_SITEMAP_BYTES)
    except zlib.error as error:
        raise FetchError("sitemap has corrupt gzip data") from error
    if unpacker.unconsumed_tail:
        raise FetchError(f"sitemap too large (over {MAX_SITEMAP_BYTES / 1e6:g} MB unzipped)")
    return text


def read_sitemap(fetcher: Fetcher, url: str, failed: list[str] | None = None, _seen: set[str] | None = None,
                 _depth: int = 0) -> dict[str, str]:
    """Map each page URL to its lastmod ('' if missing), recursing into sitemap indexes.

    Child sitemaps that fail are appended to `failed` and skipped. Without a `failed` list they raise.
    """
    if _depth > MAX_DEPTH:
        raise FetchError(f"sitemap indexes nested more than {MAX_DEPTH} deep")
    seen = _seen if _seen is not None else set()
    seen.add(url)
    body = fetcher.get(url).content
    if body[:2] == b"\x1f\x8b":
        body = unzip(body)
    try:
        root = etree.fromstring(body, etree.XMLParser(resolve_entities=False, no_network=True))
    except etree.XMLSyntaxError as error:
        raise FetchError("sitemap is not valid XML") from error
    kind = etree.QName(root).localname
    if kind not in ("urlset", "sitemapindex"):
        # Often an XHTML error page sent with a 200. Read as a sitemap it has no pages, and profiles get marked removed.
        raise FetchError(f"not a sitemap: root element is <{kind}>")

    pages: dict[str, str] = {}
    for item in root:
        if not isinstance(item.tag, str):
            continue
        values = {etree.QName(child).localname: (child.text or "").strip()
                  for child in item if isinstance(child.tag, str)}
        address = values.get("loc")
        if not address:
            continue
        found = {address: values.get("lastmod", "")}
        if kind == "sitemapindex":
            if address in seen:
                continue
            try:
                found = read_sitemap(fetcher, address, failed, seen, _depth + 1)
            except FetchError as error:
                if failed is None:
                    raise
                failed.append(f"{address} ({error})")
                continue
        for page, lastmod in found.items():
            pages[page] = max(pages.get(page, ""), lastmod)  # a page can be listed twice, once without a date
    return pages
