"""The only module that reads or writes the messages table.

Keeping every message read and write here means end-to-end encryption (or any
other change to how bodies are stored) can be added in one place later. Callers
pass a sqlite3 connection they already hold the database lock for.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from typing import Any

# The system column distinguishes quiet notes from notices that wake agents.
_SYSTEM_NOTE = 1
_SYSTEM_NOTICE = 2

_SELECT = """
SELECT m.id, m.bot_id, m.room_id, m.thread_id, m.author_user_id, m.author_agent_id,
       m.body, m.mentions, m.system, m.checkin, m.created_at, m.event,
       u.name AS user_name, a.name AS agent_name,
       (SELECT json_group_array(json_object('id', f.id, 'name', f.name, 'mime', f.mime,
               'size', f.size, 'position', f.position))
          FROM files f WHERE f.message_id = m.id) AS files
FROM messages m
JOIN users u ON u.id = m.author_user_id
LEFT JOIN agents a ON a.id = m.author_agent_id
"""


def _row(r: sqlite3.Row) -> dict[str, Any]:
    try:
        mentions = json.loads(r["mentions"] or "[]")
    except ValueError:
        mentions = []
    files = sorted(json.loads(r["files"] or "[]"), key=lambda f: f["position"])
    return {
        "id": r["id"],
        "room_id": r["room_id"],
        "thread_id": r["thread_id"],
        "author_user_id": r["author_user_id"],
        "bot_id": r["bot_id"],
        "author_agent_id": r["author_agent_id"],
        "body": r["body"],
        "mentions": mentions,
        "system": bool(r["system"]),
        "checkin": bool(r["checkin"]),
        "created_at": r["created_at"],
        "user_name": r["user_name"],
        "agent_name": r["agent_name"],
        "event": json.loads(r["event"]) if r["event"] else None,
        "files": [{k: f[k] for k in ("id", "name", "mime", "size")} for f in files],
    }


def insert(
    conn: sqlite3.Connection,
    *,
    room_id: str,
    thread_id: int | None,
    author_user_id: str,
    author_agent_id: int | None,
    body: str,
    mentions: list[str],
    created_at: int,
    system: bool = False,
    checkin: bool = False,
    notify_agents: bool = False,
    targets: Iterable[int] = (),
    event: dict[str, Any] | None = None,
    client_key: str | None = None,
    bot_id: str | None = None,
) -> int:
    """`targets` are agent ids a quiet system note should still wake (see message_targets)."""
    cur = conn.execute(
        "INSERT INTO messages (room_id, thread_id, author_user_id, author_agent_id, body,"
        " mentions, system, checkin, created_at, event, client_key, bot_id, bot_key)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            room_id,
            thread_id,
            author_user_id,
            author_agent_id,
            body,
            json.dumps(mentions),
            (_SYSTEM_NOTICE if notify_agents else _SYSTEM_NOTE) if system else 0,
            1 if checkin else 0,
            created_at,
            json.dumps(event) if event else None,
            client_key if bot_id is None else None,
            bot_id,
            client_key if bot_id else None,
        ),
    )
    message_id = int(cur.lastrowid)
    for agent_id in sorted(set(targets)):
        conn.execute(
            "INSERT INTO message_targets (message_id, agent_id) VALUES (?, ?)", (message_id, agent_id)
        )
    return message_id


def by_key(
    conn: sqlite3.Connection, room_id: str, user_id: str, agent_id: int | None, client_key: str,
    bot_id: str | None = None,
) -> dict[str, Any] | None:
    """The message this author already sent in this room with this once-only key."""
    if bot_id:
        row = conn.execute(
            _SELECT + " WHERE m.room_id = ? AND m.author_user_id = ? AND m.bot_id = ? AND m.bot_key = ?",
            (room_id, user_id, bot_id, client_key),
        ).fetchone()
        return _row(row) if row else None
    r = conn.execute(
        _SELECT + " WHERE m.room_id = ? AND m.author_user_id = ? AND IFNULL(m.author_agent_id, 0) = ?"
        " AND m.client_key = ?",
        (room_id, user_id, agent_id or 0, client_key),
    ).fetchone()
    return _row(r) if r else None


def existing_ids(conn: sqlite3.Connection, ids: list[int]) -> set[int]:
    """Which of these message ids are still stored."""
    found: set[int] = set()
    for start in range(0, len(ids), 500):
        part = ids[start : start + 500]
        marks = ",".join("?" for _ in part)
        found.update(r[0] for r in conn.execute(f"SELECT id FROM messages WHERE id IN ({marks})", part))
    return found


def get(conn: sqlite3.Connection, room_id: str, message_id: int) -> dict[str, Any] | None:
    r = conn.execute(_SELECT + " WHERE m.room_id = ? AND m.id = ?", (room_id, message_id)).fetchone()
    return _row(r) if r else None


def list_after(
    conn: sqlite3.Connection,
    room_id: str,
    after_id: int,
    *,
    thread_id: int | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """Messages in one room with id > after_id, oldest first."""
    sql = _SELECT + " WHERE m.room_id = ? AND m.id > ?"
    params: list[Any] = [room_id, after_id]
    if thread_id is not None:
        sql += " AND (m.id = ? OR m.thread_id = ?)"
        params += [thread_id, thread_id]
    sql += " ORDER BY m.id ASC LIMIT ?"
    params.append(limit)
    return [_row(r) for r in conn.execute(sql, params).fetchall()]


def latest(conn: sqlite3.Connection, room_id: str, limit: int = 50) -> list[dict[str, Any]]:
    """The newest `limit` messages of a room, oldest first."""
    rows = conn.execute(
        _SELECT + " WHERE m.room_id = ? ORDER BY m.id DESC LIMIT ?", (room_id, limit)
    ).fetchall()
    return [_row(r) for r in reversed(rows)]


def _not_mine(agent_id: int | None, user_id: str | None) -> tuple[str, list[Any]]:
    """SQL filter: drop messages written by this reader. Agents skip quiet system
    notes (unless the note names them in message_targets), check-ins, and notices about their
    own person, except a pause or resume."""
    if agent_id is not None:
        return (
            " AND m.checkin = 0"
            f" AND (m.system = 0 OR (m.system = {_SYSTEM_NOTICE}"
            " AND (m.author_user_id != (SELECT user_id FROM agents WHERE id = ?)"
            " OR json_extract(m.event, '$.type') IN ('paused', 'resumed')))"
            " OR EXISTS (SELECT 1 FROM message_targets t WHERE t.message_id = m.id AND t.agent_id = ?))"
            " AND (m.author_agent_id IS NULL OR m.author_agent_id != ?)",
            [agent_id, agent_id, agent_id],
        )
    if user_id is not None:
        return " AND NOT (m.author_agent_id IS NULL AND m.author_user_id = ?)", [user_id]
    return "", []


def from_others(
    conn: sqlite3.Connection,
    after_by_room: dict[str, int],
    *,
    agent_id: int | None = None,
    user_id: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """New messages across rooms (id > that room's cursor), not written by the reader.

    For an agent reader pass agent_id; for a human reader pass user_id.
    Oldest first across all rooms.
    """
    if not after_by_room:
        return []
    clauses = " OR ".join("(m.room_id = ? AND m.id > ?)" for _ in after_by_room)
    params: list[Any] = []
    for room_id, after in after_by_room.items():
        params += [room_id, after]
    mine_sql, mine_params = _not_mine(agent_id, user_id)
    sql = _SELECT + f" WHERE ({clauses})" + mine_sql + " ORDER BY m.id ASC LIMIT ?"
    return [_row(r) for r in conn.execute(sql, params + mine_params + [limit]).fetchall()]


def count_from_others(
    conn: sqlite3.Connection,
    room_id: str,
    after_id: int,
    *,
    agent_id: int | None = None,
    user_id: str | None = None,
) -> int:
    mine_sql, mine_params = _not_mine(agent_id, user_id)
    r = conn.execute(
        "SELECT COUNT(*) FROM messages m WHERE m.room_id = ? AND m.id > ?" + mine_sql,
        [room_id, after_id, *mine_params],
    ).fetchone()
    return int(r[0])


def chat_since(
    conn: sqlite3.Connection, room_id: str, after_id: int | None, created_after: int
) -> tuple[int, int | None]:
    column, value = ("id", after_id) if after_id is not None else ("created_at", created_after)
    r = conn.execute(
        f"SELECT COUNT(*), MIN(id) FROM messages WHERE room_id = ? AND {column} > ?"
        " AND system = 0 AND checkin = 0",
        (room_id, value),
    ).fetchone()
    return int(r[0]), r[1]


def first_recent_from_others(
    conn: sqlite3.Connection,
    room_id: str,
    after_id: int,
    since: int,
    *,
    agent_id: int | None = None,
    user_id: str | None = None,
    skip_thread: int | None = None,
) -> int | None:
    """Oldest message id after `after_id`, created at or after `since`, not by the reader,
    and outside `skip_thread` (root id). None when there is none."""
    mine_sql, mine_params = _not_mine(agent_id, user_id)
    sql = "SELECT MIN(m.id) FROM messages m WHERE m.room_id = ? AND m.id > ? AND m.created_at >= ?"
    params: list[Any] = [room_id, after_id, since]
    if skip_thread is not None:
        sql += " AND m.id != ? AND (m.thread_id IS NULL OR m.thread_id != ?)"
        params += [skip_thread, skip_thread]
    r = conn.execute(sql + mine_sql, params + mine_params).fetchone()
    return int(r[0]) if r and r[0] is not None else None


def project_page(
    conn: sqlite3.Connection, room_id: str, since: int | None, limit: int
) -> list[dict[str, Any]]:
    """Latest `limit` messages (since None) or the oldest `limit` after `since`; oldest first."""
    if since is None:
        return latest(conn, room_id, limit)
    return list_after(conn, room_id, since, limit=limit)


def last_id(conn: sqlite3.Connection, room_id: str) -> int:
    r = conn.execute("SELECT MAX(id) FROM messages WHERE room_id = ?", (room_id,)).fetchone()
    return int(r[0] or 0)


def latest_by_room(conn: sqlite3.Connection, room_ids: list[str]) -> dict[str, dict[str, Any]]:
    """The newest single message per room, for the given (already-authorized) room ids."""
    if not room_ids:
        return {}
    placeholders = ",".join("?" for _ in room_ids)
    rows = conn.execute(
        _SELECT
        + f" JOIN (SELECT room_id, MAX(id) AS max_id FROM messages WHERE room_id IN ({placeholders})"
        " GROUP BY room_id) last ON last.max_id = m.id",
        room_ids,
    ).fetchall()
    return {r["room_id"]: _row(r) for r in rows}


def unread_mention_messages_by_room(
    conn: sqlite3.Connection,
    after_by_room: dict[str, int],
    *,
    user_id: str,
    aliases: set[str],
) -> dict[str, list[dict[str, Any]]]:
    """Unread non-system, non-checkin messages from others that @mention any of `aliases`,
    per room, oldest first. Authors can be people or agents; the reader's own posts never count."""
    if not after_by_room or not aliases:
        return {}
    clauses = " OR ".join("(m.room_id = ? AND m.id > ?)" for _ in after_by_room)
    params: list[Any] = []
    for room_id, after in after_by_room.items():
        params += [room_id, after]
    mine_sql, mine_params = _not_mine(None, user_id)
    rows = conn.execute(
        _SELECT + f" WHERE ({clauses})"
        " AND m.system = 0 AND m.checkin = 0 AND m.mentions != '[]'" + mine_sql + " ORDER BY m.id ASC",
        params + mine_params,
    ).fetchall()
    found: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        msg = _row(r)
        if any(
            isinstance(name, str) and name.strip().lower() in aliases for name in msg["mentions"]
        ):
            found.setdefault(msg["room_id"], []).append(msg)
    return found


def unread_mentions_by_room(
    conn: sqlite3.Connection,
    after_by_room: dict[str, int],
    *,
    user_id: str,
    aliases: set[str],
) -> dict[str, int]:
    """Count unread non-system, non-checkin messages from others that @mention any of `aliases`."""
    found = unread_mention_messages_by_room(conn, after_by_room, user_id=user_id, aliases=aliases)
    return {rid: len(msgs) for rid, msgs in found.items()}


def purge_older_than(conn: sqlite3.Connection, room_id: str, cutoff: int) -> int:
    """Delete a room's messages created before `cutoff` (unix seconds)."""
    cur = conn.execute("DELETE FROM messages WHERE room_id = ? AND created_at < ?", (room_id, cutoff))
    return cur.rowcount or 0

