"""Downloads pages politely: paced requests, robots.txt, retries, and a stop when blocked."""
import email.utils
import random
import threading
import time
import urllib.robotparser
from collections import Counter
from urllib.parse import urlsplit

import requests

RETRY_STATUSES = {429, 500, 502, 503, 504}
CHALLENGE_TEXT = (b"just a moment...", b"cf-chl", b"challenge-platform", b"attention required! | cloudflare")


class FetchError(Exception):
    """One address could not be downloaded. `status` is the HTTP status, when there was one."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class BlockedError(Exception):
    """The site is refusing the crawler. The run should stop, not push on."""


class Pacer:
    """Spaces requests evenly across every worker."""

    def __init__(self, per_second: float) -> None:
        self.interval = 1.0 / per_second if per_second else 0.0
        self._next = 0.0
        self._lock = threading.Lock()

    def wait(self) -> None:
        with self._lock:
            now = time.monotonic()
            start = max(now, self._next)
            self._next = start + self.interval
        if start > now:
            time.sleep(start - now)

    def pause(self, seconds: float) -> None:
        """Hold every worker back, for example when the site says 'slow down'."""
        with self._lock:
            self._next = max(self._next, time.monotonic() + seconds)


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


def looks_like_challenge(response: requests.Response) -> bool:
    """True for a 'prove you are human' page. These are reported, never worked around."""
    if response.headers.get("cf-mitigated", "").lower() == "challenge":
        return True
    if response.status_code not in (403, 429, 503):
        return False
    body = response.content[:20000].lower()
    return any(text in body for text in CHALLENGE_TEXT)


class Fetcher:
    def __init__(self, user_agent: str, per_second: float = 2.0, retries: int = 4, timeout: float = 30,
                 backoff: float = 1.0, max_wait: float = 120, block_limit: int = 5, respect_robots: bool = True) -> None:
        self.user_agent = user_agent
        self.retries = retries
        self.timeout = timeout
        self.backoff = backoff
        self.max_wait = max_wait
        self.block_limit = block_limit
        self.respect_robots = respect_robots
        self.pacer = Pacer(per_second)
        self.counts: Counter[str] = Counter()
        self._blocks_in_a_row = 0
        self._lock = threading.Lock()
        self._local = threading.local()
        self._robots: dict[str, urllib.robotparser.RobotFileParser | str] = {}
        self._robots_locks: dict[str, threading.Lock] = {}

    def _session(self) -> requests.Session:
        if not hasattr(self._local, "session"):
            self._local.session = requests.Session()
            self._local.session.headers["User-Agent"] = self.user_agent
        return self._local.session

    def _count(self, key: str) -> None:
        with self._lock:
            self.counts[key] += 1

    def _robots_for(self, url: str) -> urllib.robotparser.RobotFileParser:
        """Read a site's robots.txt once. The first worker fetches it and the others wait for the answer."""
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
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
        try:
            text = self._download(origin + "/robots.txt").text
        except FetchError as error:
            # A plain "not found" means the site has no rules. Anything else means we don't know them.
            if error.status is None or error.status == 429 or not 400 <= error.status < 500:
                return f"could not read robots.txt: {error}"
            text = ""
        rules.parse(text.splitlines())
        delay = rules.crawl_delay(self.user_agent)
        if delay and float(delay) > self.pacer.interval:
            self.pacer.interval = float(delay)
        return rules

    def allowed(self, url: str) -> bool:
        return not self.respect_robots or self._robots_for(url).can_fetch(self.user_agent, url)

    def get(self, url: str) -> requests.Response:
        """Return the response, or raise FetchError / BlockedError."""
        if not self.allowed(url):
            self._count("robots_disallowed")
            raise FetchError("not allowed by robots.txt")
        return self._download(url)

    def _download(self, url: str) -> requests.Response:
        """Paced, with retries. Every request goes through here, robots.txt included."""
        problem, status = "no attempt made", None
        for attempt in range(self.retries + 1):
            if attempt:
                self._count("retries")
            self.pacer.wait()
            self._count("requests")
            wait = None
            try:
                response = self._session().get(url, timeout=self.timeout)
            except requests.RequestException as error:
                problem, status = type(error).__name__, None
                self._count("connection_errors")
            else:
                self._count(f"http_{response.status_code}")
                if looks_like_challenge(response):
                    self._blocked(url)
                    raise FetchError("site asked for a human check")
                if response.ok:
                    with self._lock:
                        self._blocks_in_a_row = 0
                    return response
                status = response.status_code
                problem = f"HTTP {status}"
                if status not in RETRY_STATUSES:
                    raise FetchError(problem, status)
                wait = parse_retry_after(response.headers.get("Retry-After"))
                if wait is not None:
                    wait = min(wait, self.max_wait)
                    self.pacer.pause(wait)
            if attempt < self.retries:
                time.sleep(wait if wait is not None else
                           min(self.max_wait, self.backoff * 2 ** attempt) * random.uniform(0.5, 1.0))
        raise FetchError(f"{problem} after {self.retries + 1} tries", status)

    def _blocked(self, url: str) -> None:
        with self._lock:
            self._blocks_in_a_row += 1
            stop = self._blocks_in_a_row >= self.block_limit
        if stop:
            raise BlockedError(
                f"{self.block_limit} human-check pages in a row, last one at {url}. Progress is saved. "
                "Ask the site owner to allow your IP address, then run again.")
