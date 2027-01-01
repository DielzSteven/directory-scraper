"""Downloads pages politely: paced requests, robots.txt, retries, and a stop when blocked."""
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
    """One address could not be downloaded. `status` is the HTTP status, when there was one."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class ChallengeError(FetchError):
    """The site asked for a human check instead of answering."""


class BlockedError(Exception):
    """The site is refusing the crawler. The run should stop, not push on."""


class StoppedError(Exception):
    """The run is stopping, so this request was given up. It will be tried again next time."""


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
    """Spaces requests to one website evenly across every worker."""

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
        """Hold every worker back, for example when the site says 'slow down'."""
        with self._lock:
            self._next = max(self._next, time.monotonic() + seconds)

    def at_least(self, seconds: float) -> None:
        with self._lock:
            self.interval = max(self.interval, seconds)


def parse_retry_after(value: str | None) -> float | None:
    """Seconds to wait from a Retry-After header, which can be a number or a date."""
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
    """True for a 'prove you are human' page. These are reported, never worked around."""
    if page.headers.get("cf-mitigated", "").lower() == "challenge":
        return True
    if page.status_code not in (403, 429, 503):
        return False
    body = page.content[:20000].lower()
    return any(text in body for text in CHALLENGE_TEXT)


def origin_of(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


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
        self._sessions: list[requests.Session] = []
        self._pacers: dict[str, Pacer] = {}
        self._robots: dict[str, urllib.robotparser.RobotFileParser | str] = {}
        self._robots_locks: dict[str, threading.Lock] = {}

    def close(self) -> None:
        for session in self._sessions:
            session.close()

    def _session(self) -> requests.Session:
        if not hasattr(self._local, "session"):
            session = requests.Session()
            session.headers["User-Agent"] = self.user_agent
            self._local.session = session
            with self._lock:
                self._sessions.append(session)
        return self._local.session

    def _count(self, key: str) -> None:
        with self._lock:
            self.counts[key] += 1

    def _pacer(self, origin: str) -> Pacer:
        """Each website has its own pace, so a slow one doesn't hold up the others."""
        with self._lock:
            return self._pacers.setdefault(origin, Pacer(self.per_second, self.stop))

    def _robots_for(self, url: str) -> urllib.robotparser.RobotFileParser:
        """Read a site's robots.txt once. The first worker fetches it and the others wait for the answer."""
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
        """Return the rules, or the reason they couldn't be read. Without them, nothing on that site is fetched."""
        rules = urllib.robotparser.RobotFileParser()
        address = origin + "/robots.txt"
        try:
            page = self._download(address)
            for _ in range(MAX_REDIRECTS):
                if page.status_code not in REDIRECT_STATUSES:
                    break
                page = self._download(urljoin(page.url, page.headers.get("Location", "")))
            text = page.content.decode("utf-8", "replace") if page.status_code == 200 else ""
        except ChallengeError as error:
            raise BlockedError(self._blocked_message(address)) from error
        except FetchError as error:
            # A plain "not found" means the site has no rules. Anything else means we don't know them.
            if error.status is None or error.status == 429 or not 400 <= error.status < 500:
                return f"could not read robots.txt: {error}"
            text = ""
        # Python only understands whole numbers here, so hand it thousandths of a second.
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
        """Return the page, following redirects. Each address on the way is checked against robots.txt."""
        for _ in range(MAX_REDIRECTS + 1):
            if not self.allowed(url):
                self._count("robots_disallowed")
                raise FetchError("not allowed by robots.txt")
            page = self._download(url)
            following = page.headers.get("Location")
            if page.status_code not in REDIRECT_STATUSES or not following:
                return page
            url = urljoin(url, following)
            if urlsplit(url).scheme not in ("http", "https"):
                raise FetchError("redirected to something that isn't a web page")
        raise FetchError(f"more than {MAX_REDIRECTS} redirects")

    def _request(self, url: str) -> Page:
        """One request, read in pieces so an endless or huge answer can't fill the memory."""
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
        """Paced, with retries. Every request goes through here, robots.txt included."""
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
        """Stop after several human checks in a row, or many in total if they come and go."""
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
