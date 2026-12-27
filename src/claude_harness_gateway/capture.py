"""Private, optional SQLite capture of accepted Messages exchanges."""

from __future__ import annotations

import asyncio
import gzip
import os
import shutil
import sqlite3
import stat
import threading
import time
from contextlib import closing
from pathlib import Path

MIN_FREE = 5 * 1024**3
MAX_REPLY = 16 * 1024**2

SCHEMA = """
CREATE TABLE IF NOT EXISTS requests (
    id INTEGER PRIMARY KEY,
    started_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    session_id TEXT NOT NULL,
    path TEXT NOT NULL,
    model TEXT NOT NULL,
    stream INTEGER NOT NULL,
    max_tokens INTEGER,
    client_version TEXT,
    anthropic_version TEXT,
    anthropic_beta TEXT,
    request_bytes INTEGER NOT NULL,
    request_gzip BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS requests_session ON requests(session_id, id);
CREATE INDEX IF NOT EXISTS requests_stream ON requests(stream, id);
CREATE TABLE IF NOT EXISTS responses (
    request_id INTEGER PRIMARY KEY REFERENCES requests(id) ON DELETE CASCADE,
    finished_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    duration_ms INTEGER NOT NULL,
    status INTEGER,
    outcome TEXT NOT NULL,
    content_type TEXT,
    content_encoding TEXT,
    response_bytes INTEGER NOT NULL,
    truncated INTEGER NOT NULL,
    response_body BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS gateway_reviews (
    request_id INTEGER NOT NULL REFERENCES requests(id) ON DELETE CASCADE,
    tool_id TEXT NOT NULL,
    reviewer_session TEXT,
    outcome TEXT NOT NULL,
    reason TEXT NOT NULL,
    PRIMARY KEY (request_id,tool_id)
);
CREATE VIEW IF NOT EXISTS history AS
    SELECT id, started_at, session_id, model, stream, max_tokens,
           status, outcome, duration_ms, request_bytes, response_bytes, truncated
    FROM requests LEFT JOIN responses ON responses.request_id = requests.id;
"""


def configured_path() -> Path | None:
    from .config import config_dir, read_object

    config = config_dir() / "capture.json"
    if not config.exists():
        return None
    data = read_object(config)
    path = Path(data["database"])
    if not path.is_absolute() or path.resolve() != path:
        raise ValueError("Use an absolute database path without symlinks")
    if "mount" in data:
        mount = Path(data["mount"])
        if not mount.is_mount() or not path.is_relative_to(mount) or path == mount:
            raise ValueError("Required database mount unavailable")
    return path


def validate(path: Path) -> None:
    # Require an existing private directory. Never create a fallback if a
    # removable drive or user mount is missing.
    directory = path.parent.lstat()
    if (
        not stat.S_ISDIR(directory.st_mode)
        or directory.st_uid != os.getuid()
        or directory.st_mode & 0o077
    ):
        raise PermissionError("Expected an owner-only directory")
    if path.exists() or path.is_symlink():
        info = path.lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_nlink != 1
            or info.st_mode & 0o077
        ):
            raise PermissionError("Expected an owner-only database")


class Capture:
    """One connection per service. Serialize disk writes away from the event loop."""

    def __init__(self, path: Path):
        self.path = path
        self.lock = threading.Lock()
        self.db: sqlite3.Connection | None = None
        self.state = "starting"

    def _open(self):
        validate(self.path)
        if shutil.disk_usage(self.path.parent).free < MIN_FREE:
            raise OSError("Insufficient free space")
        if self.db is None:
            fd = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            os.close(fd)
            db = sqlite3.connect(self.path, timeout=1, check_same_thread=False)
            try:
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("PRAGMA synchronous=NORMAL")
                db.execute("PRAGMA foreign_keys=ON")
                db.execute("PRAGMA temp_store=MEMORY")
                db.executescript(SCHEMA)
            except sqlite3.Error:
                db.close()
                raise
            self.db = db
        return self.db

    def _write(self, sql=None, args=()):
        with self.lock:
            try:
                db = self._open()
                with db:
                    row_id = db.execute(sql, args).lastrowid if sql else None
            except (OSError, sqlite3.Error, OverflowError, ValueError):
                if self.state != "degraded":
                    print(
                        "SQLite capture unavailable. Check storage and permissions.",
                        flush=True,
                    )
                self.state = "degraded"
                return None
            self.state = "enabled"
            return row_id

    async def open(self):
        await asyncio.to_thread(self._write)

    def close(self):
        with self.lock:
            if self.db is not None:
                self.db.close()
                self.db = None

    async def start(
        self,
        raw: bytes,
        payload: dict,
        headers,
        path: str,
        *,
        correlation_id: str | None = None,
    ) -> Exchange | None:
        started = time.monotonic()
        tokens = payload.get("max_tokens")
        fields = (
            correlation_id or headers["x-claude-code-session-id"],
            path,
            payload["model"],
            int(bool(payload.get("stream"))),
            tokens if type(tokens) is int and 0 <= tokens < 2**63 else None,
            headers["user-agent"].split()[0],
            headers["anthropic-version"],
            headers.get("anthropic-beta"),
            len(raw),
        )

        def insert():
            packed = gzip.compress(raw, compresslevel=1, mtime=0)
            return self._write(
                """INSERT INTO requests
                   (session_id,path,model,stream,max_tokens,client_version,
                    anthropic_version,anthropic_beta,request_bytes,request_gzip)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (*fields, packed),
            )

        row_id = await asyncio.to_thread(insert)
        return Exchange(self, row_id, started) if row_id else None


class Exchange:
    def __init__(self, capture: Capture, row_id: int, started: float):
        self.capture = capture
        self.row_id = row_id
        self.started = started
        self.body = bytearray()
        self.size = 0
        self.reviews = []

    def append(self, chunk: bytes):
        self.size += len(chunk)
        if len(self.body) < MAX_REPLY:
            self.body.extend(chunk[: MAX_REPLY - len(self.body)])

    async def finish(self, outcome: str, upstream=None) -> None:
        headers = upstream.headers if upstream is not None else {}
        values = (
            self.row_id,
            round((time.monotonic() - self.started) * 1000),
            upstream.status_code if upstream is not None else None,
            outcome,
            headers.get("content-type"),
            headers.get("content-encoding"),
            self.size,
            int(self.size > len(self.body)),
            self.body,
        )
        await asyncio.to_thread(
            self.capture._write,
            """INSERT INTO responses
               (request_id,duration_ms,status,outcome,content_type,content_encoding,
                response_bytes,truncated,response_body) VALUES (?,?,?,?,?,?,?,?,?)""",
            values,
        )
        for review in self.reviews:
            await asyncio.to_thread(
                self.capture._write,
                """INSERT INTO gateway_reviews
                   (request_id,tool_id,reviewer_session,outcome,reason) VALUES (?,?,?,?,?)""",
                (self.row_id, *review),
            )


def history(limit: int, nonstream: bool) -> int:
    path = configured_path()
    if path is None:
        print("SQLite capture disabled.")
        return 1
    validate(path)
    query = "SELECT id,started_at,model,stream,max_tokens,status,outcome,duration_ms FROM history"
    if nonstream:
        query += " WHERE stream=0"
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        print("id  UTC  model  kind  max_tokens  HTTP  outcome  ms")
        for key, at, model, stream, tokens, status, outcome, elapsed in db.execute(
            query + " ORDER BY id DESC LIMIT ?", (limit,)
        ):
            print(
                key,
                at,
                model,
                "stream" if stream else "nonstream",
                tokens,
                status,
                outcome or "unfinished",
                elapsed,
            )
    return 0


def body(row_id: int, response: bool) -> bytes:
    path = configured_path()
    if path is None:
        raise ValueError("SQLite capture disabled")
    validate(path)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        if response:
            row = db.execute(
                "SELECT response_body FROM responses WHERE request_id=?", (row_id,)
            ).fetchone()
        else:
            row = db.execute(
                "SELECT request_gzip FROM requests WHERE id=?", (row_id,)
            ).fetchone()
    if row is None:
        raise ValueError("No such body")
    return row[0] if response else gzip.decompress(row[0])
