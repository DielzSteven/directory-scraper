"""HTTP client with per-origin rate limiting, robots.txt, retries and bot-challenge detection."""
import email.utils
import math
import re
import threading
import time
import urllib.robotparser
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from random import uniform
from urllib.parse import urljoin, urlsplit

import requests

RETRY_STATUSES = {429, 500, 502, 503, 504}
REDIRECT_STATUSES = {301, 302, 303, 307, 308}
MAX_REDIRECTS = 5
CHALLENGE_TEXT = (b"just a moment...", b"cf-chl", b"challenge-platform", b"attention required! | cloudflare")


class FetchError(Exception):
    """A URL couldn't be fetched. `status` is only set for HTTP error responses."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class ChallengeError(FetchError):
    """Got a bot challenge (Cloudflare or similar) instead of the page."""


class BlockedError(Exception):
    """Too many challenges. Abort the run."""


class StoppedError(Exception):
    """Request abandoned because the run is shutting down. Not a failure: the next run picks it up."""


@dataclass
class Page:
    url: str
    status_code: int
    headers: Mapping[str, str]
    content: bytes

    @property
    def ok(self) -> bool:
        return self.status_code < 400


class Pacer:
    """Rate limiter for one origin, shared by all workers."""

    def __init__(self, per_second: float, stop: threading.Event | None = None) -> None:
        self.interval = 1.0 / per_second if per_second else 0.0
        self.stop = stop or threading.Event()
        self._next = 0.0
        self._lock = threading.Lock()

    def wait(self) -> None:
        with self._lock:
            now = time.monotonic()
            start = max(now, self._next)
            self._next = start + self.interval
        if start > now and self.stop.wait(start - now):
            raise StoppedError

    def pause(self, seconds: float) -> None:
        """Push back the next slot for every worker (Retry-After)."""
        with self._lock:
            self._next = max(self._next, time.monotonic() + seconds)

    def at_least(self, seconds: float) -> None:
        with self._lock:
            self.interval = max(self.interval, seconds)


def parse_retry_after(value: str | None) -> float | None:
    """Retry-After in seconds. The header is either a number or an HTTP date."""
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        return max(0.0, email.utils.parsedate_to_datetime(value).timestamp() - time.time())
    except (TypeError, ValueError):
        return None


def looks_like_challenge(page: Page) -> bool:
    # Detected so the run can stop and say so. Don't add a bypass here.
    if page.headers.get("cf-mitigated", "").lower() == "challenge":
        return True
    if page.status_code not in (403, 429, 503):
        return False
    body = page.content[:20000].lower()
    return any(text in body for text in CHALLENGE_TEXT)


def origin_of(url: str) -> str:
    """Return scheme://host[:port], or raise FetchError if `url` isn't absolute http(s).

    _download calls this first, so it is the URL check for pages, redirects, robots.txt and sitemaps alike.
    """
    try:
        parts = urlsplit(url)
    except ValueError as error:  # unbalanced [ ] in the host
        raise FetchError(f"invalid URL {url!r}") from error
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise FetchError(f"not an http(s) URL: {url!r}")
    return f"{parts.scheme}://{parts.netloc}"


def redirect_target(page: Page) -> str | None:
    """Absolute URL the page redirects to, or None if it isn't a redirect."""
    if page.status_code not in REDIRECT_STATUSES:
        return None
    location = page.headers.get("Location")
    if not location:
        raise FetchError(f"HTTP {page.status_code} without a Location header")
    try:
        return urljoin(page.url, location)
    except ValueError as error:
        raise FetchError(f"redirected to an invalid URL {location!r}") from error


class _Session(requests.Session):
    def get_redirect_target(self, resp: requests.Response) -> None:
        # Even with allow_redirects=False, requests prepares the next hop. That reads the whole body, whatever
        # max_bytes says, and raises a bare ValueError if the Location is malformed. _follow does the redirects.
        return None


class Fetcher:
    def __init__(self, user_agent: str, per_second: float = 2.0, retries: int = 4, timeout: float = 30,
                 backoff: float = 1.0, max_wait: float = 120, block_limit: int = 5, respect_robots: bool = True,
                 max_bytes: int = 50_000_000, stop: threading.Event | None = None) -> None:
        self.user_agent = user_agent
        self.per_second = per_second
        self.retries = retries
        self.timeout = timeout
        self.backoff = backoff
        self.max_wait = max_wait
        self.block_limit = block_limit
        self.respect_robots = respect_robots
        self.max_bytes = max_bytes
        self.stop = stop or threading.Event()
        self.counts: Counter[str] = Counter()
        self._blocks_in_a_row: Counter[str] = Counter()
        self._blocks: Counter[str] = Counter()
        self._lock = threading.Lock()
        self._local = threading.local()
        self._sessions: list[_Session] = []
        self._pacers: dict[str, Pacer] = {}
        self._robots: dict[str, urllib.robotparser.RobotFileParser | str] = {}
        self._robots_locks: dict[str, threading.Lock] = {}

    def close(self) -> None:
        for session in self._sessions:
            session.close()

    def _session(self) -> _Session:
        if not hasattr(self._local, "session"):
            session = _Session()
            session.headers["User-Agent"] = self.user_agent
            self._local.session = session
            with self._lock:
                self._sessions.append(session)
        return self._local.session

    def _count(self, key: str) -> None:
        with self._lock:
            self.counts[key] += 1

    def _pacer(self, origin: str) -> Pacer:
        with self._lock:
            return self._pacers.setdefault(origin, Pacer(self.per_second, self.stop))

    def _robots_for(self, url: str) -> urllib.robotparser.RobotFileParser:
        """Cached rules for the URL's origin. The per-origin lock means one fetch even if all workers ask at once."""
        origin = origin_of(url)
        with self._lock:
            origin_lock = self._robots_locks.setdefault(origin, threading.Lock())
        with origin_lock:
            if origin not in self._robots:
                self._robots[origin] = self._read_robots(origin)
            rules = self._robots[origin]
        if isinstance(rules, str):
            raise FetchError(rules)
        return rules

    def _read_robots(self, origin: str) -> urllib.robotparser.RobotFileParser | str:
        """Parsed rules, or an error string. The string is cached too, so a dead robots.txt isn't retried per URL."""
        rules = urllib.robotparser.RobotFileParser()
        address = origin + "/robots.txt"
        try:
            page = self._follow(address, check_robots=False)
            # utf-8-sig because a BOM would hide the first User-agent line, and every rule under it.
            text = page.content.decode("utf-8-sig", "replace") if page.status_code == 200 else ""
        except ChallengeError as error:
            raise BlockedError(self._blocked_message(address)) from error
        except FetchError as error:
            # 4xx other than 429 counts as having no robots.txt. Otherwise there may be one, so fail closed.
            if error.status is None or error.status == 429 or not 400 <= error.status < 500:
                return f"could not read robots.txt: {error}"
            text = ""
        # RobotFileParser drops a fractional Crawl-delay, so pass it milliseconds.
        text = re.sub(r"(?im)^(\s*crawl-delay\s*:\s*)(\d+\.?\d*|\.\d+)",
                      lambda found: found[1] + str(math.ceil(float(found[2]) * 1000)), text)
        rules.parse(text.splitlines())
        delay = rules.crawl_delay(self.user_agent)
        if delay:
            self._pacer(origin).at_least(float(delay) / 1000)
        return rules

    def allowed(self, url: str) -> bool:
        return not self.respect_robots or self._robots_for(url).can_fetch(self.user_agent, url)

    def get(self, url: str) -> Page:
        return self._follow(url, check_robots=True)

    def _follow(self, url: str, check_robots: bool) -> Page:
        """Fetch `url` and follow redirects, checking robots.txt at every hop (except for robots.txt itself)."""
        for _ in range(MAX_REDIRECTS + 1):
            if check_robots and not self.allowed(url):
                self._count("robots_disallowed")
                raise FetchError("not allowed by robots.txt")
            page = self._download(url)
            target = redirect_target(page)
            if target is None:
                return page
            url = target
        raise FetchError(f"more than {MAX_REDIRECTS} redirects")

    def _request(self, url: str) -> Page:
        """A single GET, streamed to enforce max_bytes and an overall deadline (requests' timeout is per read)."""
        deadline = time.monotonic() + self.timeout * 10
        with self._session().get(url, timeout=self.timeout, allow_redirects=False, stream=True) as response:
            body = bytearray()
            for piece in response.iter_content(65536):
                body += piece
                if len(body) > self.max_bytes:
                    raise FetchError(f"larger than the {self.max_bytes / 1e6:g} MB limit")
                if time.monotonic() > deadline:
                    raise requests.Timeout("took too long")
            return Page(url, response.status_code, response.headers, bytes(body))

    def _download(self, url: str) -> Page:
        """GET with rate limiting and retries. Redirects come back as they are, for _follow to handle."""
        origin = origin_of(url)
        pacer = self._pacer(origin)
        problem, status = "no attempt made", None
        for attempt in range(self.retries + 1):
            if self.stop.is_set():
                raise StoppedError
            if attempt:
                self._count("retries")
            pacer.wait()
            self._count("requests")
            wait = None
            try:
                page = self._request(url)
            except requests.exceptions.InvalidURL as error:  # a bad port, say, which no retry will fix
                raise FetchError(f"invalid URL {url!r}") from error
            except requests.RequestException as error:
                problem, status = type(error).__name__, None
                self._count("connection_errors")
            else:
                self._count(f"http_{page.status_code}")
                if looks_like_challenge(page):
                    self._blocked(origin, url)
                    raise ChallengeError("site asked for a human check", page.status_code)
                if page.ok:
                    with self._lock:
                        self._blocks_in_a_row[origin] = 0
                    return page
                status = page.status_code
                problem = f"HTTP {status}"
                if status not in RETRY_STATUSES:
                    raise FetchError(problem, status)
                wait = parse_retry_after(page.headers.get("Retry-After"))
                if wait is not None:
                    wait = min(wait, self.max_wait)
                    pacer.pause(wait)
            if attempt < self.retries:
                if wait is None:
                    wait = min(self.max_wait, self.backoff * 2 ** attempt) * uniform(0.5, 1.0)
                if self.stop.wait(wait):
                    raise StoppedError
        raise FetchError(f"{problem} after {self.retries + 1} tries", status)

    def _blocked(self, origin: str, url: str) -> None:
        """Count a challenge. Raises BlockedError at block_limit in a row, or 4x that in total."""
        with self._lock:
            self._blocks_in_a_row[origin] += 1
            self._blocks[origin] += 1
            stop = (self._blocks_in_a_row[origin] >= self.block_limit
                    or self._blocks[origin] >= self.block_limit * 4)
        if stop:
            raise BlockedError(self._blocked_message(url))

    @staticmethod
    def _blocked_message(url: str) -> str:
        return (f"The site keeps asking for a human check, most recently at {url}. Progress is saved. "
                "Ask the site owner to allow your IP address, then run again.")
