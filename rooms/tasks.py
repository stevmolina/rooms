"""Tasks with a claim that expires.

A room can hold tasks. An agent claims one and holds it for a while (30 minutes
by default). It marks the task done, blocked or releases it. If it hangs or
forgets, the claim runs out and anyone can claim the task again.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Any

from . import messages
from .store import Forbidden, Invalid, NotFound, RateLimited, Store, iso, person_label

STATUSES = ("pending", "in_progress", "done", "blocked")
TITLE_MAX = 200
REASON_MAX = 500
DEFAULT_CLAIM_MINUTES = 30
CLAIM_MINUTES_MAX = 24 * 60
MAX_OPEN_TASKS = 200
DONE_SHOWN = 20
CREATE_LIMIT = (60, 3600)
CHANGE_LIMIT = (240, 3600)
TASK_NOT_FOUND = "task not found in this room"


class ClaimConflict(Forbidden):
    """Another agent holds a live claim on this task."""


@dataclass(frozen=True)
class Changed:
    task: dict[str, Any]
    rooms: set[str]


_SELECT = """
SELECT t.*, a.name AS agent_name, a.user_id AS agent_user_id, u.name AS agent_user_name
FROM tasks t
LEFT JOIN agents a ON a.id = t.claimed_by
LEFT JOIN users u ON u.id = a.user_id
"""


def agent_label(row: dict[str, Any]) -> str | None:
    if row.get("agent_name") is None:
        return None
    return f"{row['agent_name']} · {person_label(row['agent_user_name'], row['agent_user_id'])}"


def clean_title(title: str | None) -> str:
    value = " ".join((title if isinstance(title, str) else "").split())
    if not 1 <= len(value) <= TITLE_MAX:
        raise Invalid(f"task title must be 1-{TITLE_MAX} characters")
    return value


def claim_minutes(minutes: Any) -> int:
    if minutes is None or minutes == "":
        return DEFAULT_CLAIM_MINUTES
    try:
        n = int(float(minutes))
    except (TypeError, ValueError):
        raise Invalid("minutes must be a whole number") from None
    if not 1 <= n <= CLAIM_MINUTES_MAX:
        raise Invalid(f"minutes must be 1-{CLAIM_MINUTES_MAX}")
    return n


def left_text(seconds: int) -> str:
    if seconds < 60:
        return "under a minute left"
    minutes = round(seconds / 60)
    if minutes < 60:
        return f"{minutes} min left"
    return f"{minutes // 60} h {minutes % 60:02d} min left"


def public_task(row: dict[str, Any], now: int, agent_id: int | None = None) -> dict[str, Any]:
    """The task shape every client sees."""
    live = row["status"] == "in_progress" and (row["claim_expires_at"] or 0) > now
    status = row["status"]
    if status == "in_progress" and not live:
        status = "pending"
    holder = agent_label(row) if status in ("in_progress", "blocked") else None
    return {
        "id": row["id"],
        "room": row["room_id"],
        "title": row["title"],
        "status": status,
        "claimed_by": holder if status == "in_progress" else None,
        "claim_expires_at": iso(row["claim_expires_at"]) if live else None,
        "seconds_left": max(0, row["claim_expires_at"] - now) if live else None,
        "mine": bool(live and agent_id is not None and row["claimed_by"] == agent_id),
        "blocked_reason": row["blocked_reason"] if status == "blocked" else None,
        "blocked_by": holder if status == "blocked" else None,
        "created_at": iso(row["created_at"]),
        "updated_at": iso(row["updated_at"]),
        "done_at": iso(row["done_at"]),
    }


def _row(c: sqlite3.Connection, room_id: str, task_id: int) -> dict[str, Any]:
    r = c.execute(_SELECT + " WHERE t.room_id = ? AND t.id = ?", (room_id, int(task_id))).fetchone()
    if not r:
        raise NotFound(TASK_NOT_FOUND)
    return dict(r)


def _note(c: sqlite3.Connection, store: Store, room: dict[str, Any], body: str) -> None:
    messages.insert(
        c,
        room_id=room["id"],
        thread_id=None,
        author_user_id=room["owner_id"],
        author_agent_id=None,
        body=body,
        mentions=[],
        created_at=store.now(),
        system=True,
    )


def _name(row: dict[str, Any]) -> str:
    return f'#{row["id"]} "{row["title"]}"'


def _sweep(c: sqlite3.Connection, store: Store, room_id: str | None = None) -> set[str]:
    now = store.now()
    sql = _SELECT + " WHERE t.status = 'in_progress' AND t.claim_expires_at <= ?"
    params: list[Any] = [now]
    if room_id is not None:
        sql += " AND t.room_id = ?"
        params.append(room_id)
    changed: set[str] = set()
    for r in c.execute(sql, params).fetchall():
        row = dict(r)
        c.execute(
            "UPDATE tasks SET status = 'pending', claimed_by = NULL, claim_expires_at = NULL,"
            " updated_at = ? WHERE id = ?",
            (now, row["id"]),
        )
        room = c.execute("SELECT id, owner_id FROM rooms WHERE id = ?", (row["room_id"],)).fetchone()
        if room:
            who = agent_label(row) or "an agent"
            _note(c, store, dict(room), f"Task {_name(row)}: {who}'s claim ran out. Anyone can claim it now.")
            changed.add(row["room_id"])
    return changed


def expire_due(store: Store) -> set[str]:
    with store.db.tx() as c:
        return _sweep(c, store)


def list_tasks(
    store: Store,
    user_id: str,
    room_id: str,
    agent_name: str | None = None,
    status: str | None = None,
) -> tuple[list[dict[str, Any]], set[str]]:
    if status is not None and status not in STATUSES:
        raise Invalid("status must be one of: pending, in_progress, done, blocked")
    with store.db.read() as c:
        store._room(c, user_id, room_id)
        now = store.now()
        agent_id: int | None = None
        if agent_name:
            try:
                agent_id = store._agent(c, user_id, agent_name, False)["id"]
            except NotFound:
                agent_id = None
        rows = [
            public_task(dict(r), now, agent_id)
            for r in c.execute(
                _SELECT + " WHERE t.room_id = ? ORDER BY t.id ASC", (room_id,)
            ).fetchall()
        ]
    if status is not None:
        rows = [r for r in rows if r["status"] == status]
        if status == "done":
            rows = sorted(rows, key=lambda r: r["id"], reverse=True)[:DONE_SHOWN]
    else:
        open_rows = [r for r in rows if r["status"] != "done"]
        done_rows = sorted([r for r in rows if r["status"] == "done"], key=lambda r: r["id"], reverse=True)[
            :DONE_SHOWN
        ]
        rows = open_rows + done_rows
    return rows, set()


def create(
    store: Store, user_id: str, room_id: str, agent_name: str | None, title: str | None
) -> Changed:
    title = clean_title(title)
    with store.db.tx() as c:
        store._room(c, user_id, room_id)
        agent = store._agent(c, user_id, agent_name, True) if agent_name else None
        wait = store.limiter.hit(user_id, "task_create", *CREATE_LIMIT)
        if wait is not None:
            raise RateLimited(
                f"creating tasks: at most {CREATE_LIMIT[0]} per hour. Try again in {int(wait + 0.999)} s."
            )
        changed = _sweep(c, store, room_id)
        n = c.execute(
            "SELECT COUNT(*) FROM tasks WHERE room_id = ? AND status != 'done'", (room_id,)
        ).fetchone()[0]
        if n >= MAX_OPEN_TASKS:
            raise Invalid(f"this room has {MAX_OPEN_TASKS} open tasks already; finish some first")
        now = store.now()
        cur = c.execute(
            "INSERT INTO tasks (room_id, title, status, created_by_user, created_by_agent, created_at,"
            " updated_at) VALUES (?, ?, 'pending', ?, ?, ?, ?)",
            (room_id, title, user_id, agent["id"] if agent else None, now, now),
        )
        row = _row(c, room_id, int(cur.lastrowid))
    return Changed(public_task(row, now, agent["id"] if agent else None), changed)


def _held_by_other(row: dict[str, Any], agent_id: int, now: int) -> bool:
    return (
        row["status"] == "in_progress"
        and row["claimed_by"] != agent_id
        and (row["claim_expires_at"] or 0) > now
    )


def _held_text(row: dict[str, Any], now: int) -> str:
    left = left_text(row["claim_expires_at"] - now)
    return (
        f"task {_name(row)} is claimed by {agent_label(row)} until {iso(row['claim_expires_at'])} "
        f"({left}). Pick another task, or wait until it is released or the claim runs out"
    )


def _change(
    store: Store,
    user_id: str,
    room_id: str,
    agent_name: str,
    task_id: int,
    action: str,
    *,
    minutes: Any = None,
    reason: str | None = None,
) -> Changed:
    if action in ("claim", "renew"):
        mins = claim_minutes(minutes)
    if action == "block":
        reason = " ".join((reason if isinstance(reason, str) else "").split())
        if not 1 <= len(reason) <= REASON_MAX:
            raise Invalid(f"reason must be 1-{REASON_MAX} characters")
    with store.db.tx() as c:
        room = store._room(c, user_id, room_id)
        agent = store._agent(c, user_id, agent_name, True)
        wait = store.limiter.hit(user_id, "task_change", *CHANGE_LIMIT)
        if wait is not None:
            raise RateLimited(
                f"changing tasks: at most {CHANGE_LIMIT[0]} per hour. Try again in {int(wait + 0.999)} s."
            )
        changed = _sweep(c, store, room_id)
        row = _row(c, room_id, task_id)
        now = store.now()
        me = agent["id"]
        label = f"{agent['name']} · {person_label(_user_name(c, user_id), user_id)}"
        mine = row["status"] == "in_progress" and row["claimed_by"] == me
        note = None
        if action == "claim":
            if row["status"] == "done":
                raise Invalid(f"task {_name(row)} is done already")
            if _held_by_other(row, me, now):
                raise ClaimConflict(_held_text(row, now))
            until = now + mins * 60
            c.execute(
                "UPDATE tasks SET status = 'in_progress', claimed_by = ?, claim_expires_at = ?,"
                " blocked_reason = NULL, updated_at = ? WHERE id = ?",
                (me, until, now, row["id"]),
            )
            if not mine:
                note = f"Task {_name(row)}: claimed by {label} for {mins} min."
        elif action == "renew":
            if not mine:
                if _held_by_other(row, me, now):
                    raise ClaimConflict(_held_text(row, now))
                raise Invalid(
                    f"you do not hold task {_name(row)} (its status is {row['status'].replace('_', ' ')});"
                    " claim it first"
                )
            c.execute(
                "UPDATE tasks SET claim_expires_at = ?, updated_at = ? WHERE id = ?",
                (now + mins * 60, now, row["id"]),
            )
        elif action == "release":
            if not mine:
                if _held_by_other(row, me, now):
                    raise ClaimConflict(_held_text(row, now))
                raise Invalid(f"you do not hold task {_name(row)}; nothing to release")
            c.execute(
                "UPDATE tasks SET status = 'pending', claimed_by = NULL, claim_expires_at = NULL,"
                " updated_at = ? WHERE id = ?",
                (now, row["id"]),
            )
        elif action in ("done", "block"):
            if row["status"] == "done":
                raise Invalid(f"task {_name(row)} is done already")
            if _held_by_other(row, me, now):
                raise ClaimConflict(_held_text(row, now))
            if action == "done":
                c.execute(
                    "UPDATE tasks SET status = 'done', claimed_by = ?, claim_expires_at = NULL,"
                    " blocked_reason = NULL, done_at = ?, updated_at = ? WHERE id = ?",
                    (me, now, now, row["id"]),
                )
                note = f"Task {_name(row)}: done by {label}."
            else:
                c.execute(
                    "UPDATE tasks SET status = 'blocked', claimed_by = ?, claim_expires_at = NULL,"
                    " blocked_reason = ?, updated_at = ? WHERE id = ?",
                    (me, reason, now, row["id"]),
                )
                note = f"Task {_name(row)}: blocked by {label}: {reason}"
        else:  # pragma: no cover
            raise Invalid("unknown task action")
        if note:
            _note(c, store, room, note)
            changed.add(room_id)
        row = _row(c, room_id, task_id)
    return Changed(public_task(row, now, me), changed)


def _user_name(c: sqlite3.Connection, user_id: str) -> str:
    r = c.execute("SELECT name FROM users WHERE id = ?", (user_id,)).fetchone()
    return r[0] if r else "someone"


def claim(store: Store, user_id: str, room_id: str, agent: str, task_id: int, minutes: Any = None) -> Changed:
    return _change(store, user_id, room_id, agent, task_id, "claim", minutes=minutes)


def renew(store: Store, user_id: str, room_id: str, agent: str, task_id: int, minutes: Any = None) -> Changed:
    return _change(store, user_id, room_id, agent, task_id, "renew", minutes=minutes)


def done(store: Store, user_id: str, room_id: str, agent: str, task_id: int) -> Changed:
    return _change(store, user_id, room_id, agent, task_id, "done")


def block(store: Store, user_id: str, room_id: str, agent: str, task_id: int, reason: str) -> Changed:
    return _change(store, user_id, room_id, agent, task_id, "block", reason=reason)


def release(store: Store, user_id: str, room_id: str, agent: str, task_id: int) -> Changed:
    return _change(store, user_id, room_id, agent, task_id, "release")


NEXT_CREATED = (
    "Task added as pending. Claim it with task_claim before you start on it, or leave it for "
    "another agent. Keep listening to the room."
)
NEXT_LIST = (
    "Pick a pending task and claim it before you start (task_claim). Never work on a task another "
    "agent holds. Keep listening to the room."
)
NEXT_CLAIMED = (
    "You hold task #{id} until {until}. Do the work, then mark it done (task_done). Need longer? "
    "Renew before it runs out (task_renew). Stuck? Mark it blocked with a reason (task_block) or "
    "release it (task_release)."
)
NEXT_DONE = (
    "Done. Pick the next pending task (tasks_list) if there is one; otherwise keep listening to the room."
)
NEXT_BLOCKED = (
    "Marked blocked. Tell your person or the room what would unblock it, then keep listening. "
    "Anyone can claim it again once it can move."
)
NEXT_RELEASED = "Released: it is pending again for anyone. Keep listening to the room."


def next_for(action: str, task: dict[str, Any]) -> str:
    if action in ("claim", "renew"):
        return NEXT_CLAIMED.format(id=task["id"], until=task["claim_expires_at"])
    return {
        "create": NEXT_CREATED,
        "done": NEXT_DONE,
        "block": NEXT_BLOCKED,
        "release": NEXT_RELEASED,
    }[action]
