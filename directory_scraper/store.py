"""Remembers what has been collected, so a run can resume or pick up only what changed."""
import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS profiles (
  id TEXT PRIMARY KEY, url TEXT NOT NULL, lastmod TEXT, scraped_lastmod TEXT,
  status TEXT NOT NULL DEFAULT 'pending', error TEXT, hash TEXT, data TEXT,
  first_scraped TEXT, last_scraped TEXT, removed_at TEXT);
CREATE TABLE IF NOT EXISTS photos (
  profile_id TEXT NOT NULL, url TEXT NOT NULL, position INTEGER, caption TEXT,
  status TEXT NOT NULL DEFAULT 'pending', error TEXT, file TEXT, sha256 TEXT,
  bytes INTEGER, width INTEGER, height INTEGER, PRIMARY KEY (profile_id, url));
CREATE INDEX IF NOT EXISTS photo_status ON photos(status);
CREATE INDEX IF NOT EXISTS photo_url ON photos(url);
CREATE TABLE IF NOT EXISTS runs (
  id INTEGER PRIMARY KEY, started TEXT, finished TEXT, outcome TEXT, report TEXT);
CREATE TABLE IF NOT EXISTS changes (run_id INTEGER, profile_id TEXT, change TEXT);
"""


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Store:
    def __init__(self, path: str | Path) -> None:
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript(SCHEMA)
        self.lock = threading.Lock()

    def close(self) -> None:
        with self.lock:
            self.db.close()

    def rows(self, sql: str, args: Any = ()) -> list[sqlite3.Row]:
        with self.lock:
            return self.db.execute(sql, args).fetchall()

    def value(self, sql: str, args: Any = ()) -> Any:
        return self.rows(sql, args)[0][0]

    def write(self, sql: str, args: Any = ()) -> sqlite3.Cursor:
        with self.lock, self.db:
            return self.db.execute(sql, args)

    def start_run(self) -> int:
        return self.write("INSERT INTO runs (started) VALUES (?)", (now(),)).lastrowid or 0

    def finish_run(self, run_id: int, outcome: str, report: dict[str, Any]) -> None:
        self.write("UPDATE runs SET finished=?, outcome=?, report=? WHERE id=?",
                   (now(), outcome, json.dumps(report), run_id))

    def sync_sitemap(self, run_id: int, listed: dict[str, tuple[str, str]], mark_removed: bool = True) -> list[str]:
        """Record the sitemap. Returns profile ids that are no longer listed."""
        with self.lock, self.db:
            known = {row["id"]: row for row in self.db.execute("SELECT id, removed_at FROM profiles")}
            for profile_id, (url, lastmod) in listed.items():
                if profile_id not in known:
                    self.db.execute("INSERT INTO profiles (id, url, lastmod) VALUES (?,?,?)",
                                    (profile_id, url, lastmod))
                else:
                    self.db.execute("UPDATE profiles SET url=?, lastmod=? WHERE id=?", (url, lastmod, profile_id))
                    if known[profile_id]["removed_at"]:
                        self.db.execute("UPDATE profiles SET removed_at=NULL, status='pending', hash=NULL WHERE id=?",
                                        (profile_id,))
            gone = [i for i, row in known.items() if i not in listed and not row["removed_at"]]
            if mark_removed:
                for profile_id in gone:
                    self.db.execute("UPDATE profiles SET removed_at=? WHERE id=?", (now(), profile_id))
                    self.db.execute("INSERT INTO changes VALUES (?,?,'removed')", (run_id, profile_id))
            return gone

    def profiles_to_fetch(self) -> list[sqlite3.Row]:
        """New pages, pages with a newer date, and pages that failed or never finished."""
        return self.rows("SELECT id, url, lastmod FROM profiles WHERE removed_at IS NULL AND "
                         "(status != 'done' OR lastmod IS NOT scraped_lastmod) ORDER BY id")

    def save_profile(self, run_id: int, profile_id: str, lastmod: str, digest: str, data: dict[str, Any],
                     photos: list[dict[str, str]]) -> str | None:
        """Everything from one page is saved together, so a crash can't leave half a profile."""
        with self.lock, self.db:
            old = self.db.execute("SELECT hash FROM profiles WHERE id=?", (profile_id,)).fetchone()["hash"]
            change = "added" if old is None else "changed" if old != digest else None
            if change:
                self.db.execute("INSERT INTO changes VALUES (?,?,?)", (run_id, profile_id, change))
            self.db.execute(
                "UPDATE profiles SET status='done', error=NULL, hash=?, data=?, scraped_lastmod=?, "
                "first_scraped=COALESCE(first_scraped, ?), last_scraped=? WHERE id=?",
                (digest, json.dumps(data, ensure_ascii=False), lastmod, now(), now(), profile_id))
            wanted = {photo["url"] for photo in photos}
            for row in self.db.execute("SELECT url FROM photos WHERE profile_id=?", (profile_id,)).fetchall():
                if row["url"] not in wanted:
                    self.db.execute("UPDATE photos SET status='removed' WHERE profile_id=? AND url=?",
                                    (profile_id, row["url"]))
            for position, photo in enumerate(photos, 1):
                self.db.execute(
                    "INSERT INTO photos (profile_id, url, position, caption) VALUES (?,?,?,?) "
                    "ON CONFLICT DO UPDATE SET position=excluded.position, caption=excluded.caption, "
                    "status=CASE WHEN photos.status='removed' THEN 'pending' ELSE photos.status END",
                    (profile_id, photo["url"], position, photo["caption"]))
        return change

    def fail_profile(self, profile_id: str, error: str) -> None:
        self.write("UPDATE profiles SET status='failed', error=? WHERE id=?", (error, profile_id))

    def photos_to_fetch(self) -> list[sqlite3.Row]:
        return self.rows("SELECT ph.* FROM photos ph JOIN profiles p ON p.id=ph.profile_id "
                         "WHERE p.removed_at IS NULL AND ph.status IN ('pending','failed') "
                         "ORDER BY ph.profile_id, ph.position")

    def photo_file(self, url: str) -> str | None:
        """A file already saved from this address, for any profile."""
        found = self.rows("SELECT file FROM photos WHERE url=? AND status='done' LIMIT 1", (url,))
        return found[0]["file"] if found else None

    def save_photo(self, photo: Any, **info: Any) -> None:
        self.write("UPDATE photos SET status='done', error=NULL, file=:file, sha256=:sha256, bytes=:bytes, "
                   "width=:width, height=:height WHERE profile_id=:profile_id AND url=:url",
                   {**info, "profile_id": photo["profile_id"], "url": photo["url"]})

    def fail_photo(self, photo: Any, error: str) -> None:
        self.write("UPDATE photos SET status='failed', error=? WHERE profile_id=? AND url=?",
                   (error, photo["profile_id"], photo["url"]))
