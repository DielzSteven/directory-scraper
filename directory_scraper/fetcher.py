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
    """One address could not be downloaded."""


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
        self._robots: dict[str, urllib.robotparser.RobotFileParser] = {}

    def _session(self) -> requests.Session:
        if not hasattr(self._local, "session"):
            self._local.session = requests.Session()
            self._local.session.headers["User-Agent"] = self.user_agent
        return self._local.session

    def _count(self, key: str) -> None:
        with self._lock:
            self.counts[key] += 1

    def _robots_for(self, url: str) -> urllib.robotparser.RobotFileParser:
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        with self._lock:
            if origin in self._robots:
                return self._robots[origin]
        rules = urllib.robotparser.RobotFileParser()
        try:
            answer = self._session().get(origin + "/robots.txt", timeout=self.timeout)
            rules.parse(answer.text.splitlines() if answer.status_code == 200 else [])
        except requests.RequestException as error:
            raise FetchError(f"could not read robots.txt: {type(error).__name__}") from error
        with self._lock:
            self._robots[origin] = rules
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

        problem = "no attempt made"
        for attempt in range(self.retries + 1):
            if attempt:
                self._count("retries")
            self.pacer.wait()
            self._count("requests")
            wait = None
            try:
                response = self._session().get(url, timeout=self.timeout)
            except requests.RequestException as error:
                problem = type(error).__name__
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
                problem = f"HTTP {response.status_code}"
                if response.status_code not in RETRY_STATUSES:
                    raise FetchError(problem)
                wait = parse_retry_after(response.headers.get("Retry-After"))
                if wait is not None:
                    wait = min(wait, self.max_wait)
                    self.pacer.pause(wait)
            if attempt < self.retries:
                time.sleep(wait if wait is not None else
                           min(self.max_wait, self.backoff * 2 ** attempt) * random.uniform(0.5, 1.0))
        raise FetchError(f"{problem} after {self.retries + 1} tries")

    def _blocked(self, url: str) -> None:
        with self._lock:
            self._blocks_in_a_row += 1
            stop = self._blocks_in_a_row >= self.block_limit
        if stop:
            raise BlockedError(
                f"{self.block_limit} human-check pages in a row, last one at {url}. Progress is saved. "
                "Ask the site owner to allow your IP address, then run again.")
