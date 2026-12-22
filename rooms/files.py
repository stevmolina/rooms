"""Files sent in a room. The only module that touches the files table and the folder behind it.

A file is stored under a random id, never under its name. It belongs to its uploader until a
message in the same room names it; after that every member of the room can download it, and it
lives as long as the message and the room do.
"""

from __future__ import annotations

import os
import re
import secrets
import sqlite3
import unicodedata
from pathlib import Path
from typing import Any

from . import messages

FILE_MAX_BYTES = 20 * 1024 * 1024
ROOM_FILES_MAX_BYTES = 1024 * 1024 * 1024
FILES_PER_MESSAGE = 10
MIN_FREE_BYTES = 1024 * 1024 * 1024  # no upload may leave less free disk than this
UNNAMED_SECONDS = 24 * 3600  # a file no message named is deleted after this
FILE_NAME_MAX = 200
_MIME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]{0,62}/[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]{0,62}")


def new_file_id() -> str:
    return "f_" + secrets.token_urlsafe(16)


def clean_file_name(name: str | None) -> str:
    """Safe for a download header: no control or format characters, path parts or quotes."""
    value = unicodedata.normalize("NFC", name or "")
    value = "".join(ch for ch in value if not unicodedata.category(ch).startswith("C"))
    value = value.replace("\\", "/").rsplit("/", 1)[-1].replace('"', "'").strip().lstrip(".")
    if len(value) > FILE_NAME_MAX:
        stem, ext = os.path.splitext(value)
        ext = ext[:20]
        value = stem[: FILE_NAME_MAX - len(ext)] + ext
    return value or "file"


def clean_mime(mime: str | None) -> str:
    value = (mime or "").strip().lower()
    return value if _MIME_RE.fullmatch(value) else "application/octet-stream"


def public_file(row: dict[str, Any]) -> dict[str, Any]:
    return {k: row[k] for k in ("id", "name", "mime", "size")}


class FileFolder:
    """The bytes on disk. Paths are only ever built from ids this server made."""

    def __init__(self, directory: str | Path):
        self.directory = Path(directory)

    def path(self, file_id: str) -> Path:
        return self.directory / file_id

    def new_part(self) -> Path:
        """Where an upload is streamed before it has a row."""
        self.directory.mkdir(parents=True, exist_ok=True)
        return self.directory / f"{secrets.token_urlsafe(16)}.part"

    def delete(self, file_ids: list[str]) -> None:
        for file_id in file_ids:
            self.path(file_id).unlink(missing_ok=True)

    def sweep(self, keep: set[str], older_than: float) -> None:
        """Delete what has no row: a crashed upload, or a room deleted before the unlink."""
        if not self.directory.is_dir():
            return
        for path in self.directory.iterdir():
            ours = path.name.startswith("f_") or path.suffix == ".part"
            if ours and path.name not in keep and path.is_file():
                if path.stat().st_mtime < older_than:
                    path.unlink(missing_ok=True)


def room_bytes(c: sqlite3.Connection, room_id: str) -> int:
    return int(c.execute("SELECT COALESCE(SUM(size), 0) FROM files WHERE room_id = ?", (room_id,)).fetchone()[0])


def add(
    c: sqlite3.Connection,
    *,
    file_id: str,
    room_id: str,
    user_id: str,
    name: str,
    mime: str,
    size: int,
    created_at: int,
) -> None:
    c.execute(
        "INSERT INTO files (id, room_id, user_id, name, mime, size, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (file_id, room_id, user_id, name, mime, size, created_at),
    )


def get(c: sqlite3.Connection, room_id: str, file_id: str) -> dict[str, Any] | None:
    r = c.execute("SELECT * FROM files WHERE room_id = ? AND id = ?", (room_id, file_id)).fetchone()
    return dict(r) if r else None


def attach(
    c: sqlite3.Connection, room_id: str, user_id: str, message_id: int, file_ids: list[str]
) -> bool:
    """Give the sender's unnamed files of this room to a message. False when one is not theirs."""
    for position, file_id in enumerate(file_ids):
        cur = c.execute(
            "UPDATE files SET message_id = ?, position = ?"
            " WHERE id = ? AND room_id = ? AND user_id = ? AND message_id IS NULL",
            (message_id, position, file_id, room_id, user_id),
        )
        if not cur.rowcount:
            return False
    return True


def ids_in_room(c: sqlite3.Connection, room_id: str) -> list[str]:
    return [r[0] for r in c.execute("SELECT id FROM files WHERE room_id = ?", (room_id,))]


def all_ids(c: sqlite3.Connection) -> set[str]:
    return {r[0] for r in c.execute("SELECT id FROM files")}


def purge(c: sqlite3.Connection, now: int) -> list[str]:
    """Drop rows of files whose message is gone, and of files no message named for a day.
    Returns their ids, for the caller to delete from disk after the commit."""
    rows = c.execute("SELECT id, message_id, created_at FROM files").fetchall()
    live = messages.existing_ids(c, [r["message_id"] for r in rows if r["message_id"] is not None])
    gone = [
        r["id"]
        for r in rows
        if (r["message_id"] is not None and r["message_id"] not in live)
        or (r["message_id"] is None and r["created_at"] <= now - UNNAMED_SECONDS)
    ]
    c.executemany("DELETE FROM files WHERE id = ?", [(file_id,) for file_id in gone])
    return gone
