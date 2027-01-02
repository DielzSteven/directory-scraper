"""One run: read the sitemap, collect what's new or changed, download photos, write the results."""
import hashlib
import io
import json
import re
import threading
import time
from collections import Counter
from collections.abc import Callable, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from itertools import islice
from pathlib import Path
from typing import Any

from PIL import Image

from .config import Config, check_config
from .export import export_all
from .fetcher import BlockedError, Fetcher, FetchError, StoppedError
from .parser import fetch_children, parse_profile
from .report import write_report
from .sitemap import read_sitemap
from .store import Store, now

WINDOWS_RESERVED = {"con", "prn", "aux", "nul", *(f"{port}{n}" for port in ("com", "lpt") for n in range(10))}
EXTENSIONS = {"JPEG": "jpg", "PNG": "png", "WEBP": "webp", "GIF": "gif"}
# If this share of profiles vanishes at once, the sitemap is probably broken, so nothing is marked removed.
MAX_REMOVED_SHARE = 0.2
# Work is handed out a little at a time, so a long list doesn't fill the memory.
QUEUED_PER_WORKER = 4


def safe_name(text: str) -> str:
    """A profile id becomes a folder name. It can't point somewhere else, or clash with another id's folder."""
    name = re.sub(r"[^A-Za-z0-9_-]+", "_", text)[:100] or "_"
    if name != text or name != name.lower() or name in WINDOWS_RESERVED:
        name += "-" + hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()[:8]
    return name


def match_profiles(pages: dict[str, str], pattern: str) -> tuple[dict[str, tuple[str, str]], int, int]:
    """Keep sitemap addresses that are profiles, keyed by the id in the address.

    Also returns how many addresses aren't profiles, and how many were left out because their id was taken.
    """
    listed: dict[str, tuple[str, str]] = {}
    other = clashes = 0
    for url, lastmod in pages.items():
        found = re.search(pattern, url)
        if not found:
            other += 1
        elif found["id"] not in listed:
            listed[found["id"]] = (url, lastmod)
        else:
            first, first_lastmod = listed[found["id"]]
            listed[found["id"]] = (first, max(first_lastmod, lastmod))
            # The same address with http or https, or with a slash at the end, is the same page.
            clashes += re.sub(r"^https?:|/$", "", first) != re.sub(r"^https?:|/$", "", url)
    return listed, other, clashes


class Run:
    def __init__(self, config: Config, out: str | Path, per_second: float | None = None, workers: int | None = None,
                 limit: int | None = None, log: Callable[[str], Any] = print) -> None:
        check_config(config)
        self.config, self.limit, self.log = config, limit, log
        self.out = Path(out)
        self.out.mkdir(parents=True, exist_ok=True)
        polite = config.get("politeness", {})
        self.stop = threading.Event()
        self.workers = workers or polite.get("workers", 4)
        self.fetcher = Fetcher(
            user_agent=config["user_agent"],
            per_second=polite.get("requests_per_second", 2) if per_second is None else per_second,
            retries=polite.get("retries", 4), timeout=polite.get("timeout", 30),
            backoff=polite.get("backoff", 1.0), max_wait=polite.get("max_wait", 120),
            max_bytes=int(polite.get("max_file_mb", 50) * 1_000_000), stop=self.stop)
        self.store = Store(self.out / "state.sqlite")
        self.blocked: str | None = None
        self.checked: Counter[str] = Counter()

    def profile(self, row: Any) -> None:
        response = self.fetcher.get(row["url"])
        record, links, photos = parse_profile(response.content, row["url"], self.config)
        missing = [name for name in self.config.get("required", []) if record.get(name) in (None, "")]
        if missing:
            raise FetchError("page is missing: " + ", ".join(missing))
        children = fetch_children(self.fetcher, row["url"], row["id"], self.config)
        data = {"record": record, "links": links, "children": children}
        digest = hashlib.sha256(json.dumps([data, photos], sort_keys=True).encode()).hexdigest()
        change = self.store.save_profile(self.run_id, row["id"], row["lastmod"], digest, data, photos)
        self.checked[change or "unchanged"] += 1

    def photo(self, rows: list[Any]) -> None:
        """Save one photo for every profile that shows it. The address is only downloaded once."""
        url = rows[0]["url"]
        saved = self.store.photo_file(url)
        if saved and (self.out / saved).is_file():
            body = (self.out / saved).read_bytes()
        else:
            body = self.fetcher.get(url).content
        try:
            with Image.open(io.BytesIO(body)) as image:
                image.load()
                extension, (width, height) = EXTENSIONS.get(image.format or ""), image.size
        except Exception:  # noqa: BLE001 - Pillow raises all sorts of errors on damaged files
            extension = None
        if not extension:
            raise FetchError("file is not a readable photo")
        digest = hashlib.sha256(body).hexdigest()
        for row in rows:
            folder = self.out / "photos" / safe_name(row["profile_id"])
            target = folder / f"{hashlib.sha1(url.encode()).hexdigest()[:10]}.{extension}"
            part = target.with_suffix(".part")
            try:
                folder.mkdir(parents=True, exist_ok=True)
                part.write_bytes(body)
                part.replace(target)
            except OSError as error:  # only this copy failed, so the others keep theirs
                self.store.fail_photo(row, f"couldn't be saved: {error.strerror}")
                continue
            self.store.save_photo(row, file=target.relative_to(self.out).as_posix(), sha256=digest,
                                  bytes=len(body), width=width, height=height)

    def fail_photos(self, rows: list[Any], error: str) -> None:
        for row in rows:
            self.store.fail_photo(row, error)

    def _each(self, rows: Sequence[Any], work: Callable[[Any], None], fail: Callable[[Any, str], None],
              label: str) -> None:
        """Run `work` over the rows. One failure is recorded and never stops the others."""
        def task(row: Any) -> None:
            if self.stop.is_set():
                return
            try:
                work(row)
            except StoppedError:
                return  # left as it was, for the next run
            except BlockedError as error:
                self.blocked = str(error)
                self.stop.set()
            except FetchError as error:
                fail(row, str(error))
            except Exception as error:  # noqa: BLE001 - a page in a shape we didn't expect
                fail(row, f"{type(error).__name__}: {error}"[:300])

        total, finished, step = len(rows), 0, max(1, len(rows) // 10)
        waiting = iter(rows)
        with ThreadPoolExecutor(self.workers) as pool:
            try:
                running: set[Future[None]] = {
                    pool.submit(task, row) for row in islice(waiting, self.workers * QUEUED_PER_WORKER)}
                while running:
                    done, running = wait(running, return_when=FIRST_COMPLETED)
                    for job in done:
                        job.result()  # raises if the failure itself couldn't be saved, such as a full disk
                        finished += 1
                        if finished % step == 0 or finished == total:
                            self.log(f"  {label}: {finished:,} of {total:,}")
                    running |= {pool.submit(task, row) for row in islice(waiting, len(done))}
            except BaseException:  # includes Ctrl+C
                self.stop.set()
                pool.shutdown(wait=False, cancel_futures=True)
                raise

    def go(self) -> dict[str, Any]:
        try:
            return self._go()
        finally:
            self.fetcher.close()
            self.store.close()

    def _go(self) -> dict[str, Any]:
        started, clock = now(), time.monotonic()
        self.run_id = self.store.start_run()
        first = self.store.value("SELECT COUNT(*) FROM profiles") == 0
        outcome, warnings = "finished", []
        unread: list[str] = []
        self.log("Reading the sitemap")
        pages = read_sitemap(self.fetcher, self.config["sitemap"], unread)
        listed, other, clashes = match_profiles(pages, self.config["profile_url"])
        if unread:
            warnings.append(f"These parts of the sitemap couldn't be read: {', '.join(unread)}. Their profiles "
                            "weren't checked, and nothing was marked as removed.")
        if clashes:
            warnings.append(f"{clashes:,} address{'es' if clashes > 1 else ''} in the sitemap had the same id as "
                            "another, so only the first was collected. Check the profile_url setting.")
        if self.limit:
            listed = dict(sorted(listed.items())[:self.limit])
        active = self.store.value("SELECT COUNT(*) FROM profiles WHERE removed_at IS NULL")
        known = {row["id"] for row in self.store.rows("SELECT id FROM profiles WHERE removed_at IS NULL")}
        gone = len(known - listed.keys())
        trust = not self.limit and not unread and not (active and gone / active > MAX_REMOVED_SHARE)
        self.store.sync_sitemap(self.run_id, listed, mark_removed=trust)
        if gone and not trust and not self.limit and not unread:
            warnings.append(f"The sitemap lost {gone:,} of {active:,} profiles at once, which looks like a fault on "
                       "the site. Nothing was marked as removed.")
        for warning in warnings:
            self.log("Warning: " + warning)

        profiles = self.store.profiles_to_fetch()
        if self.limit:
            profiles = [row for row in profiles if row["id"] in listed]
        self.log(f"{len(listed):,} profiles in the sitemap, {len(profiles):,} to collect")
        self._each(profiles, self.profile, lambda row, e: self.store.fail_profile(row["id"], e), "profiles")
        photos = [] if self.stop.is_set() else [row for row in self.store.photos_to_fetch()
                                                if not self.limit or row["profile_id"] in listed]
        if photos:
            by_address: dict[str, list[Any]] = {}
            for row in photos:
                by_address.setdefault(row["url"], []).append(row)
            shared = len(photos) - len(by_address)
            self.log(f"{len(by_address):,} photos to download" + (f", and {shared:,} repeats of them" if shared else ""))
            self._each(list(by_address.values()), self.photo, self.fail_photos, "photos")
        if self.blocked:
            outcome = "stopped"
            warnings.insert(0, self.blocked)
            self.log("Stopped: " + self.blocked)

        entities, notes = export_all(self.store, self.config, self.out)
        for note in notes:
            self.log("Warning: " + note)
        report = self._report(listed, other, entities, first, started, time.monotonic() - clock, outcome,
                              " ".join(warnings + notes) or None)
        report["sitemap_problems"] = unread
        report["profiles"]["all_accounted_for"] &= not unread
        self.store.finish_run(self.run_id, outcome, report)
        write_report(report, self.out)
        return report

    def _report(self, listed: dict[str, tuple[str, str]], other: int, entities: dict[str, int], first: bool,
                started: str, seconds: float, outcome: str, warning: str | None) -> dict[str, Any]:
        """Count only the profiles this run was asked for. The output folder can hold more from earlier runs."""
        profiles = [row for row in self.store.rows(
            "SELECT id, status, data IS NOT NULL AS has_data FROM profiles WHERE removed_at IS NULL")
            if row["id"] in listed]
        status = Counter(row["status"] for row in profiles)
        older = sum(row["has_data"] for row in profiles if row["status"] == "failed")
        changes = Counter(row["change"] for row in self.store.rows(
            "SELECT change FROM changes WHERE run_id=?", (self.run_id,)))
        photos = [row for row in self.store.rows(
            "SELECT ph.* FROM photos ph JOIN profiles p ON p.id=ph.profile_id WHERE p.removed_at IS NULL "
            "ORDER BY ph.profile_id, ph.position") if row["profile_id"] in listed]
        photo = Counter(row["status"] for row in photos)
        problems = [{"kind": "profile", "profile_id": r["id"], "url": r["url"], "error": r["error"]}
                    for r in self.store.rows("SELECT id, url, error FROM profiles WHERE status='failed' "
                                             "AND removed_at IS NULL ORDER BY id")
                    if r["id"] in listed]
        problems += [{"kind": "photo", "profile_id": r["profile_id"], "url": r["url"], "error": r["error"]}
                     for r in photos if r["status"] == "failed"]
        size = sum(row["bytes"] for row in photos if row["status"] == "done")
        counted = status["done"] + status["failed"]
        return {
            "name": self.config["name"], "sitemap": self.config["sitemap"], "first_run": first, "limit": self.limit,
            "outcome": outcome, "warning": warning, "started": started, "seconds": round(seconds, 1),
            "profiles": {"in_sitemap": len(listed), "collected": status["done"], "failed": status["failed"],
                         "not_reached": status["pending"], "older_copies": older,
                         "all_accounted_for": counted == len(listed) and not status["pending"]},
            "photos": {"found": photo["done"] + photo["failed"] + photo["pending"], "downloaded": photo["done"],
                       "failed": photo["failed"], "not_reached": photo["pending"], "bytes": size},
            "changes": {k: changes[k] for k in ("added", "changed", "removed")},
            "checked_but_same": self.checked["unchanged"],
            "other_sitemap_pages": other, "entities": entities, "requests": dict(self.fetcher.counts),
            "problems": problems}
