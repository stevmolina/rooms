"""Domain logic. Every function that touches a room takes the acting user and
checks membership. A non-member and a missing room get the same NotFound.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import re
import secrets
import shutil
import sqlite3
import string
import threading
import time
import unicodedata
from collections import defaultdict, deque
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from PIL import Image

from . import files, messages
from .db import Database

BODY_MAX = 8000
RACE_SECONDS = 120  # see send(): recent unseen messages stay unread
READ_LIMIT = 50
ROOM_NAME_MAX = 80
NOTICE_MAX = 4000
AGENT_NAME_MAX = 40
MENTIONS_MAX = 20
SESSION_DAYS = 14
AUTO_REPLY_HOURS = (0, 1, 8, 24)
SYSTEM_AUTHOR = "Rooms"
DEFAULT_RETENTION_DAYS = 90
NAME_MAX = 60
MAX_MEMBERSHIPS = 100
MAX_OWNED_ROOMS = 50
MAX_PROJECT_ROOMS = 200  # project rooms per owner; they do not count toward the two caps above
MAX_WAKE_TOKENS = 10
MAX_MACHINE_TOKENS = 20  # live machine tokens per person
MACHINE_TOKEN_TOUCH_SECONDS = 60  # last_used_at is written at most this often
CHECKIN_MAX = 500
PROJECT_PAGE_MAX = 50
PROJECT_NOTICE = (
    "Project room for {key}. Every agent session working in this repo checks in here on start."
    " Before touching something shared (main, CI, a device or simulator, a shared server, rules"
    " files), read the latest messages. Say here when you take or release a shared resource."
    " If another session's work blocks you, message it here instead of working around it."
    " Keep messages short."
)
MAX_LISTEN_TOKENS = 20  # live listen tokens per person
LISTEN_HOURS_MAX = 168  # seven days
# No-MCP agent sign-in (device flow) and its HTTP API tokens.
DEVICE_TTL = 1800  # seconds a device code / user code lives (30 minutes)
DEVICE_COLLECT_SECONDS = 300  # after an approval, how long the agent has to collect its token
DEVICE_INTERVAL = 5  # seconds between token polls
MAX_PENDING_DEVICES = 500
MAX_PENDING_PER_INVITER = 20
AGENT_TOKEN_DAYS = 30
MAX_AGENT_TOKENS = 20
MAX_EXPLICIT_CONTACTS = 500
MAX_PENDING_USER_INVITES_PER_ROOM = 100
# Fixed window for a direct user invite. Same default as a link invite, and
# inside the 30-day maximum. The client cannot choose a longer one.
USER_INVITE_HOURS = 72
MAX_AGENT_OPT_INS = 50
EMAIL_MAX = 254
CONTACT_QUERY_MAX = 120
_USER_CODE_ALPHABET = "BCDFGHJKLMNPQRSTVWXZ"  # no vowels: no accidental words; no 0/O, 1/I
# action -> (max events, window in seconds), per user (or per key, for the
# unauthenticated agent start: per invite, and for everyone together)
DEFAULT_LIMITS: dict[str, tuple[int, int]] = {
    "send": (30, 60),
    "room_create": (10, 3600),
    "invite": (20, 3600),
    "contact_add": (20, 3600),
    "invite_respond": (60, 3600),
    "agent_opt_in": (60, 3600),
    "agent_start": (20, 3600),
    "agent_start_owner": (60, 3600),
    "device_view": (30, 60),
    "status": (60, 60),
    "memory": (60, 3600),
    "mission": (30, 3600),
    "work": (240, 3600),
    "result": (60, 3600),
    "upload": (120, 3600),
    "ask": (20, 3600),
    "handle_try": (20, 3600),  # asking for an alias tells you whether it is taken
    "handle_change": (5, 86400),
    "bots": (60, 3600),
    "file_upload": (100, 3600),  # per room
}

FEATURES = ("handles", "members", "bots", "files", "once")
CODE_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"  # Crockford base32
HANDLE_HOLD_DAYS = 30
RESERVED_HANDLES = frozenset(
    "admin administrator agent all api bot channel everyone here help me moderator null official"
    " owner pokebots rooms root security staff support system undefined".split()
)
MESSAGE_KEY_MAX = 80
MAX_BOTS = 24
BOT_LOOK = re.compile(r"[\x21-\x7e]{1,120}")
_HANDLE_RE = re.compile(r"[a-z0-9][a-z0-9_-]{2,23}")

STATUSES = ("working", "done", "needs_you")
STATUS_NOTE_MAX = 140
STATUS_STALE_SECONDS = 6 * 3600
INBOX_FILTERS = ("all", "unread", "needs_you", "pinned", "paused", "archived")
INBOX_SORTS = ("recent", "created", "name", "unread")
INBOX_VIEWS = ("list", "grid")
PREVIEW_MAX = 140

_PROJECT_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_AGENT_NAME_RE = re.compile(r"^[A-Za-z0-9 _.\-]{1,40}$")
_EMAIL_RE = re.compile(r"^[^@\s<>\"'\\]+@[^@\s<>\"'\\]+\.[^@\s<>\"'\\]+$")
_MENTION_RE = re.compile(r"(?<![\w@])@([A-Za-z0-9][A-Za-z0-9_.\-]{0,39})")
_ROOM_ID_ALPHABET = string.ascii_lowercase + string.digits


class RoomsError(Exception):
    """An error whose message is safe to show to the caller."""


class Unauthenticated(RoomsError):
    pass


class NotFound(RoomsError):
    pass


class Forbidden(RoomsError):
    pass


class Invalid(RoomsError):
    pass


class InvalidInvite(Invalid):
    pass


class Conflict(RoomsError):
    pass


class RateLimited(RoomsError):
    pass


class TooLarge(Invalid):
    pass


ROOM_NOT_FOUND = "room not found"
INVITE_NOT_VALID = "invite not valid"
INVITE_USED_UP = "This invite link was used up."
DEVICE_NOT_FOUND = "this code expired or does not exist; ask your agent to start again"
DEVICE_USED = "this code was already used"


def checked_bot_id(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value):
        raise Invalid("invalid bot id")
    return value


def clean_avatar(value: Any) -> str | None:
    if value is None:
        return None
    prefix = "data:image/png;base64,"
    if not isinstance(value, str) or len(value) > 32768 or not value.startswith(prefix):
        raise Invalid("expected a small PNG data URL")
    try:
        raw = base64.b64decode(value[len(prefix) :], validate=True)
        if max(int.from_bytes(raw[i : i + 4], "big") for i in (16, 20)) > 256:
            raise Invalid("avatar dimensions exceed 256 pixels")
        with Image.open(io.BytesIO(raw), formats=["PNG"]) as image:
            if max(image.size) > 256 or image.is_animated:
                raise Invalid("expected one small PNG image")
            # Rebuild from pixels so EXIF, text, profiles and trailing data never travel.
            pixels = image.convert("RGBA")
            pixels.info.clear()
            buf = io.BytesIO()
            pixels.save(buf, format="PNG")
    except (OSError, ValueError, SyntaxError, EOFError, Image.DecompressionBombError) as exc:
        raise Invalid("invalid PNG avatar") from exc
    result = prefix + base64.b64encode(buf.getvalue()).decode("ascii")
    if len(result) > 32768:
        raise Invalid("encoded avatar too large")
    return result


def invite_error_text(exc: InvalidInvite) -> str:
    reason = "This invite link is not valid." if str(exc) == INVITE_NOT_VALID else str(exc)
    return f"{reason} Ask the person who invited you for a new link."


def sha256(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(int(ts), UTC).isoformat().replace("+00:00", "Z")


# Characters that could fake the "Agent · Name #tag" layout, after NFKC.
_NAME_STRIP = set("·#@\u2022\u2027\u2219\u22c5\u30fb\u0387\u16eb\u2e31\u2e33")


def clean_display_name(name: str | None) -> str:
    """A person's display name, safe to show next to the author tag.

    NFKC folds full-width look-alikes; then control, format (bidi, zero-width),
    line/paragraph separator and private-use characters go, as do '·', '#',
    '@' and middle-dot look-alikes. Whitespace collapses; max 60 characters.
    """
    value = unicodedata.normalize("NFKC", name or "")
    kept = []
    for ch in value:
        if ch in _NAME_STRIP:
            kept.append(" ")
            continue
        cat = unicodedata.category(ch)
        if cat in ("Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"):
            kept.append(" " if cat in ("Cc", "Zl", "Zp") else "")
            continue
        kept.append(" " if ch.isspace() else ch)
    value = " ".join("".join(kept).split())[:NAME_MAX].strip()
    return value or "someone"


def user_tag(user_id: str) -> str:
    """4 stable hex chars from the user id, so two people named alike differ."""
    return hashlib.sha256(user_id.encode()).hexdigest()[:4]


def person_label(name: str, user_id: str) -> str:
    return f"{name} #{user_tag(user_id)}"


def author_label(m: dict[str, Any]) -> str:
    if m.get("system"):
        return SYSTEM_AUTHOR
    person = person_label(m["user_name"], m["author_user_id"])
    if m["author_agent_id"] is None:
        return person
    return f"{m['agent_name']} · {person}"


def person(user_id: str, name: str) -> dict[str, Any]:
    """The person shape every client sees. Never carries an email."""
    return {"id": user_id, "name": name, "tag": user_tag(user_id), "label": person_label(name, user_id)}


def normalize_handle(value: str | None) -> str:
    """'@Ana_1' -> 'ana_1'; '' when it cannot be an alias."""
    text = value.strip().removeprefix("@").lower() if isinstance(value, str) else ""
    return text if _HANDLE_RE.fullmatch(text) else ""


def normalize_code(value: str | None) -> str:
    """'7k3m-q9td' -> '7K3MQ9TD' (O reads as 0, I and L as 1); '' when it is not an ID."""
    text = value.upper().replace("-", "").replace(" ", "") if isinstance(value, str) else ""
    text = text.translate(str.maketrans("OIL", "011"))
    return text if len(text) == 8 and all(ch in CODE_ALPHABET for ch in text) else ""


def public_message(m: dict[str, Any]) -> dict[str, Any]:
    """The message shape every client sees."""
    return {
        "id": m["id"],
        "room": m["room_id"],
        "thread": m["thread_id"],
        "author": author_label(m),
        "kind": "system" if m.get("system") else "human" if m["author_agent_id"] is None else "agent",
        "body": m["body"],
        "mentions": m["mentions"],
        "checkin": bool(m.get("checkin")),
        "at": iso(m["created_at"]),
        "author_id": m["author_user_id"],
        "agent": m["agent_name"],
        **({"bot_id": m["bot_id"]} if m.get("bot_id") else {}),
        "event": m["event"],
        "files": m["files"],
    }


def normalize_project_key(value: str | None) -> str:
    """A repo name from a plain name, owner/repo, or an https or ssh git URL.

    "pokebots", "stevmolina/pokebots", "https://github.com/stevmolina/pokebots.git" and
    "git@github.com:stevmolina/pokebots.git" all give "pokebots"."""
    text = (value if isinstance(value, str) else "").strip().lower()
    text = text.rstrip("/").replace("\\", "/").split("?")[0].split("#")[0]
    key = text.rsplit("/", 1)[-1].rsplit(":", 1)[-1]
    key = key.removesuffix(".git").lstrip(".")
    if not _PROJECT_KEY_RE.match(key):
        raise Invalid("project key must be a repo name like 'pokebots' or 'owner/pokebots'")
    return key


def clean_agent_name(name: str | None) -> str:
    value = " ".join((name or "").split())
    if not _AGENT_NAME_RE.match(value):
        raise Invalid(
            "agent name must be 1-40 characters: letters, digits, spaces, '-', '_' or '.'"
        )
    return value


def clean_status(status: str | None, note: str | None = None) -> tuple[str, str]:
    """Validate a status and its one-line note. Returns (status, note)."""
    value = (status or "").strip().lower().replace("-", "_").replace(" ", "_")
    if value not in STATUSES:
        raise Invalid("status must be one of: working, done, needs_you")
    text = " ".join((note or "").split())
    if len(text) > STATUS_NOTE_MAX:
        raise Invalid(f"status note is longer than {STATUS_NOTE_MAX} characters")
    return value, text


def parse_mentions(body: str, explicit: list[str] | None = None) -> list[str]:
    seen: dict[str, str] = {}
    candidates = [m.rstrip(".") for m in _MENTION_RE.findall(body)]
    for raw in explicit or []:
        candidates.append(str(raw).strip().lstrip("@"))
    for name in candidates:
        name = " ".join(name.split())
        if not name or len(name) > AGENT_NAME_MAX:
            continue
        seen.setdefault(name.lower(), name)
        if len(seen) >= MENTIONS_MAX:
            break
    return list(seen.values())


def user_mention_aliases(name: str | None) -> set[str]:
    """Lowercase @mention targets that refer to this person (e.g. 'Steven', 'Steven.Molina')."""
    cleaned = " ".join((name or "").split()).strip().lower()
    if not cleaned:
        return set()
    aliases = {cleaned}
    words = cleaned.split(" ")
    if words and (len(words[0]) >= 2 or len(words) == 1):
        aliases.add(words[0])
    if len(words) > 1:
        for sep in ("", ".", "_", "-"):
            aliases.add(sep.join(words))
    return aliases


_FENCE_MARKER_RE = re.compile(r"```[^\n`]*")


def message_preview_text(body: str | None, limit: int = PREVIEW_MAX) -> str:
    """Single-line message snippet safe for compact inbox rows."""
    cleaned = _FENCE_MARKER_RE.sub(" ", "" if body is None else str(body))
    text = " ".join(cleaned.split())
    if len(text) > limit:
        return text[: limit - 1].rstrip() + "…"
    return text


def short_message_author(m: dict[str, Any], user_id: str) -> str:
    """Compact author label for an inbox preview ('You', 'Renzo', 'Claude', 'Codex · Mati', 'Rooms')."""
    if m.get("system"):
        return SYSTEM_AUTHOR
    if m.get("author_agent_id") is not None:
        agent_name = str(m["agent_name"] or "Agent")
        if m["author_user_id"] == user_id:
            return agent_name
        first = str(m["user_name"] or "").split(" ", 1)[0]
        return f"{agent_name} · {first}" if first else agent_name
    if m["author_user_id"] == user_id:
        return "You"
    return str(m["user_name"] or "Someone")


# Rooms the T3 coding tool opens per session: "t3-" + 8 hex + "-" + 16 hex. Only a project room
# (the check-in room an agent creates, whose key is its own name) with exactly this name counts,
# so a person's hand-made room that merely looks similar is never collapsed.
_SESSION_ROOM_RE = re.compile(r"t3-[0-9a-f]{8}-[0-9a-f]{16}")

HOME_RECENT_LIMIT = 8
HOME_FAVORITES_LIMIT = 5


def is_agent_session_room(name: str | None, project_key: str | None) -> bool:
    """A temporary agent session room (project room named t3-<8 hex>-<16 hex>)."""
    return bool(
        project_key
        and name
        and project_key == name
        and _SESSION_ROOM_RE.fullmatch(name)
    )


def build_home(
    rooms: list[dict[str, Any]],
    *,
    recent_limit: int = HOME_RECENT_LIMIT,
    favorites_limit: int = HOME_FAVORITES_LIMIT,
) -> dict[str, Any]:
    """Personal Home from `list_inbox` rows. Every room appears at most once, in the first
    section that claims it: Needs you, then Favorites, then Recent.

    - Needs you: any room with an unread @mention of the person or an agent waiting on them,
      archived and agent-session rooms included. Never capped.
    - Favorites: the person's pins (not archived, not needing them), up to `favorites_limit`;
      the rest are counted in `more_favorites`.
    - Recent: the last `recent_limit` rooms the person opened in a browser (not archived, not
      an agent session), minus rooms already shown above.
    - Sessions: remaining agent-session rooms, collapsed (not archived, not shown above).
    """
    needs = [r for r in rooms if r["needs_you"]]
    needs.sort(key=lambda r: (-r["needs_you_at"], -r["activity_at"], r["name"].casefold(), r["id"]))
    shown = {r["id"] for r in needs}

    pins = [r for r in rooms if r["pinned"] and not r["archived"] and r["id"] not in shown]
    pins.sort(key=lambda r: (-int(r["pinned_at"] or 0), r["name"].casefold(), r["id"]))
    favorites = pins[:favorites_limit]
    shown.update(r["id"] for r in favorites)

    visited = [
        r
        for r in rooms
        if r["visited_at"] is not None and not r["archived"] and not r["is_session"]
    ]
    visited.sort(
        key=lambda r: (-int(r["visited_at"]), -int(r.get("visit_seq") or 0), r["name"].casefold(), r["id"])
    )
    recent = [r for r in visited[:recent_limit] if r["id"] not in shown]
    shown.update(r["id"] for r in recent)

    sessions = [
        r for r in rooms if r["is_session"] and not r["archived"] and r["id"] not in shown
    ]
    sessions.sort(key=lambda r: (-r["activity_at"], -r["last_message_id"], r["id"]))
    return {
        "needs_you": needs,
        "favorites": favorites,
        "more_favorites": len(pins) - len(favorites),
        "recent": recent,
        "sessions": sessions,
        "archived_count": sum(1 for r in rooms if r["archived"]),
        "has_visit_history": any(r["visited_at"] is not None for r in rooms),
        "total": len(rooms),
    }


def filter_and_sort_inbox(
    rooms: list[dict[str, Any]],
    *,
    flt: str = "all",
    sort: str = "recent",
    q: str = "",
    include_archived: bool = False,
) -> list[dict[str, Any]]:
    """Apply filter tab, room-name search, and sort order (pinned rooms stay on top).

    Archived rooms (a personal setting) are left out unless `include_archived`, the Archived
    filter is on, a search is typed (so an archived room can still be found), or the Needs you
    filter is on and the room needs the person (an @mention is never hidden by an archive)."""
    active_filter = flt if flt in INBOX_FILTERS else "all"
    active_sort = sort if sort in INBOX_SORTS else "recent"
    needle = (q or "").strip().lower()

    out: list[dict[str, Any]] = []
    for r in rooms:
        archived = bool(r.get("archived"))
        if active_filter == "archived":
            if not archived:
                continue
        elif archived and not (include_archived or needle or (active_filter == "needs_you")):
            continue
        if active_filter == "unread" and not r["unread"]:
            continue
        if active_filter == "needs_you" and not r["needs_you"]:
            continue
        if active_filter == "pinned" and not r["pinned"]:
            continue
        if active_filter == "paused" and not r["paused"]:
            continue
        if needle and needle not in str(r["name"]).lower():
            continue
        out.append(r)

    if active_sort == "created":
        out.sort(key=lambda r: (-int(r["pinned"]), -r["created_at"], r["name"].casefold(), r["id"]))
    elif active_sort == "name":
        out.sort(key=lambda r: (-int(r["pinned"]), r["name"].casefold(), r["id"]))
    elif active_sort == "unread":
        out.sort(
            key=lambda r: (
                -int(r["pinned"]),
                -r["unread"],
                -r["activity_at"],
                -r["last_message_id"],
                r["name"].casefold(),
                r["id"],
            )
        )
    else:
        out.sort(
            key=lambda r: (
                -int(r["pinned"]),
                -r["activity_at"],
                -r["last_message_id"],
                -r["created_at"],
                r["name"].casefold(),
                r["id"],
            )
        )
    return out


PRESENCE_SECONDS = 120  # a wait or listen this recent counts as "listening"


def ago(seconds: int) -> str:
    """'1m', '4m', '3h' or '2d': how long ago, as short as it reads."""
    if seconds < 3600:
        return f"{max(1, seconds // 60)}m"
    if seconds < 86400:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"


def presence(last: int | None, now: int) -> dict[str, Any]:
    """Is this agent listening in the room? From the last time it held a wait or listen."""
    if last is None:
        return {"listening": False, "last_listen_at": None, "presence": "not listening yet"}
    age = max(0, now - last)
    if age <= PRESENCE_SECONDS:
        return {"listening": True, "last_listen_at": iso(last), "presence": "listening"}
    return {"listening": False, "last_listen_at": iso(last), "presence": f"left {ago(age)} ago"}


def safe_next(value: str | None) -> str:
    """Only same-site relative paths: starts with '/', not '//' or '/\\'. Else the room list."""
    if not value or not isinstance(value, str):
        return "/rooms"
    if not value.startswith("/") or value.startswith("//") or "\\" in value:
        return "/rooms"
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in value):
        return "/rooms"
    return value


def _room_id() -> str:
    return "r_" + "".join(secrets.choice(_ROOM_ID_ALPHABET) for _ in range(10))


class RateLimiter:
    """Per-user sliding windows, in memory (one process)."""

    def __init__(self, clock: Callable[[], float]):
        self.clock = clock
        self.lock = threading.Lock()
        self.hits: dict[tuple[str, str], deque[float]] = defaultdict(deque)

    def hit(self, user_id: str, action: str, limit: int, window: int) -> float | None:
        """Record one event. Returns seconds to wait if over the limit (not recorded)."""
        now = self.clock()
        key = (user_id, action)
        with self.lock:
            q = self.hits[key]
            while q and q[0] <= now - window:
                q.popleft()
            if len(q) >= limit:
                return max(1.0, q[0] + window - now)
            q.append(now)
            return None


_LIMIT_TEXT = {
    "send": "too many messages",
    "room_create": "too many new rooms",
    "invite": "too many invites",
    "contact_add": "too many contact adds",
    "invite_respond": "too many invite responses",
    "agent_opt_in": "too many agent opt-in changes",
    "agent_start": "too many agent sign-ins for this invite",
    "agent_start_owner": "too many agent sign-ins for this person's invites",
    "device_view": "too many code lookups",
    "handle_try": "too many alias requests",
    "handle_change": "too many alias changes",
    "bots": "too many bot list changes",
    "file_upload": "too many files in this room",
    "status": "too many status updates",
    "memory": "too many memory updates",
    "mission": "too many new missions",
    "work": "too many mission changes",
    "result": "too many results",
    "upload": "too many uploads",
    "ask": "too many asks",
}


class Store:
    def __init__(
        self, db: Database, clock: Callable[[], float] = time.time, files_dir: str | None = None
    ):
        self.db = db
        self.folder = files.FileFolder(files_dir or Path(db.path).resolve().parent / "files")
        self.file_max_bytes = files.FILE_MAX_BYTES
        self.room_files_max_bytes = files.ROOM_FILES_MAX_BYTES
        self.min_free_bytes = files.MIN_FREE_BYTES
        self.clock = clock
        self.limits: dict[str, tuple[int, int]] = dict(DEFAULT_LIMITS)
        self.limiter = RateLimiter(clock)
        self.on_join: Callable[[str], None] | None = None

    def _rate(self, user_id: str, action: str) -> None:
        limit, window = self.limits[action]
        wait = self.limiter.hit(user_id, action, limit, window)
        if wait is not None:
            per = {60: "minute", 3600: "hour", 86400: "day"}.get(window, f"{window} s")
            raise RateLimited(
                f"{_LIMIT_TEXT[action]}: at most {limit} per {per}. Try again in {int(wait + 0.999)} s."
            )

    def now(self) -> int:
        return int(self.clock())

    # ---- users -------------------------------------------------------

    def upsert_user(self, user_id: str, email: str, name: str) -> dict[str, Any]:
        name = clean_display_name(name or email.split("@", 1)[0])
        with self.db.tx() as c:
            c.execute(
                "INSERT INTO users (id, email, name, created_at) VALUES (?, ?, ?, ?)"
                " ON CONFLICT(id) DO UPDATE SET email = excluded.email, name = excluded.name",
                (user_id, email.lower(), name, self.now()),
            )
        return {"id": user_id, "email": email.lower(), "name": name}

    def get_user(self, user_id: str) -> dict[str, Any] | None:
        r = self.db.one("SELECT id, email, name FROM users WHERE id = ?", (user_id,))
        return dict(r) if r else None

    def ensure_user(self, user_id: str, email: str, name: str) -> dict[str, Any]:
        """Return the user row, writing only when it is new or changed."""
        name = clean_display_name(name or email.split("@", 1)[0])
        current = self.get_user(user_id)
        if current and current["email"] == email.lower() and current["name"] == name:
            return current
        return self.upsert_user(user_id, email, name)

    def profile(self, user_id: str) -> dict[str, Any] | None:
        """The signed-in person, with their stable ID (made on first use) and alias."""
        with self.db.tx() as c:
            r = c.execute(
                "SELECT id, email, name, code, handle FROM users WHERE id = ?", (user_id,)
            ).fetchone()
            if not r:
                return None
            code = r["code"]
            while not code:
                code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(8))
                if c.execute("SELECT 1 FROM users WHERE code = ?", (code,)).fetchone():
                    code = None
                else:
                    c.execute("UPDATE users SET code = ? WHERE id = ?", (code, user_id))
        return {
            "id": r["id"],
            "name": r["name"],
            "email": r["email"],
            "tag": user_tag(r["id"]),
            "code": f"{code[:4]}-{code[4:]}",
            "handle": r["handle"],
        }

    def set_handle(self, user_id: str, handle: str | None) -> None:
        """Take an alias. The old one stays held for this person for a while."""
        value = normalize_handle(handle)
        if not value:
            raise Invalid(
                "an alias is 3-24 characters: letters, digits, '-' and '_', starting with a letter or digit"
            )
        now = self.now()
        with self.db.tx() as c:
            current = c.execute("SELECT handle FROM users WHERE id = ?", (user_id,)).fetchone()["handle"]
            if current == value:
                return
            self._rate(user_id, "handle_try")
            taken = c.execute(
                "SELECT 1 FROM users WHERE handle = ? AND id != ? UNION ALL"
                " SELECT 1 FROM handle_holds WHERE handle = ? AND user_id != ? AND held_until > ?",
                (value, user_id, value, user_id, now),
            ).fetchone()
            if taken or value in RESERVED_HANDLES:
                raise Conflict("that alias is taken")
            self._rate(user_id, "handle_change")
            if current:
                c.execute(
                    "INSERT OR REPLACE INTO handle_holds (handle, user_id, held_until) VALUES (?, ?, ?)",
                    (current, user_id, now + HANDLE_HOLD_DAYS * 86400),
                )
            c.execute("DELETE FROM handle_holds WHERE handle = ?", (value,))
            c.execute("UPDATE users SET handle = ? WHERE id = ?", (value, user_id))

    def _pokebots_has_activity(
        self, c: sqlite3.Connection, pokebots_sub: str, own: sqlite3.Row
    ) -> bool:
        return bool(
            (own["email"] or "").strip()
            or c.execute(
                "SELECT 1 FROM users WHERE id = ? AND handle IS NOT NULL", (pokebots_sub,)
            ).fetchone()
            or c.execute("SELECT 1 FROM members WHERE user_id = ? LIMIT 1", (pokebots_sub,)).fetchone()
            or c.execute("SELECT 1 FROM rooms WHERE owner_id = ? LIMIT 1", (pokebots_sub,)).fetchone()
            or c.execute(
                "SELECT 1 FROM agents WHERE user_id = ? AND lower(name) != 'rooms api' LIMIT 1",
                (pokebots_sub,),
            ).fetchone()
            or c.execute(
                "SELECT 1 FROM messages WHERE author_user_id = ? LIMIT 1", (pokebots_sub,)
            ).fetchone()
            or c.execute(
                "SELECT 1 FROM invites WHERE created_by = ? LIMIT 1", (pokebots_sub,)
            ).fetchone()
            or c.execute(
                "SELECT 1 FROM tasks WHERE created_by_user = ? LIMIT 1", (pokebots_sub,)
            ).fetchone()
            or c.execute(
                "SELECT 1 FROM work_events WHERE user_id = ? LIMIT 1", (pokebots_sub,)
            ).fetchone()
            or c.execute(
                "SELECT 1 FROM room_memory WHERE user_id = ? LIMIT 1", (pokebots_sub,)
            ).fetchone()
            or c.execute(
                "SELECT 1 FROM listen_tokens WHERE user_id = ? LIMIT 1", (pokebots_sub,)
            ).fetchone()
            or c.execute(
                "SELECT 1 FROM web_sessions WHERE user_id = ? LIMIT 1", (pokebots_sub,)
            ).fetchone()
            or c.execute(
                "SELECT 1 FROM wake_tokens WHERE user_id = ? LIMIT 1", (pokebots_sub,)
            ).fetchone()
            or c.execute(
                "SELECT 1 FROM agent_tokens WHERE user_id = ? LIMIT 1", (pokebots_sub,)
            ).fetchone()
            or c.execute(
                "SELECT 1 FROM contacts WHERE user_id = ? OR contact_user_id = ? LIMIT 1",
                (pokebots_sub, pokebots_sub),
            ).fetchone()
            or c.execute(
                "SELECT 1 FROM room_user_invites WHERE inviter_user_id = ? OR invitee_user_id = ? LIMIT 1",
                (pokebots_sub, pokebots_sub),
            ).fetchone()
            or c.execute(
                "SELECT 1 FROM agent_invite_opt_in WHERE user_id = ? LIMIT 1", (pokebots_sub,)
            ).fetchone()
        )

    def get_pokebots_link(self, pokebots_sub: str) -> dict[str, str] | None:
        r = self.db.one(
            "SELECT u.id, u.email, u.name, l.linked_via "
            "FROM pokebots_links l JOIN users u ON u.id = l.user_id "
            "WHERE l.pokebots_sub = ?",
            (pokebots_sub,),
        )
        if not r:
            return None
        return {
            "sub": r["id"],
            "email": r["email"],
            "name": r["name"],
            "linked_via": r["linked_via"],
        }

    def find_pokebots_email_candidate(
        self, pokebots_sub: str, verified_email: str
    ) -> dict[str, str] | None:
        """Read-only lookup of a unique unlinked non-Pokebots user matching `verified_email`."""
        email = verified_email.strip().lower()
        if not email:
            return None
        with self.db.tx() as c:
            if c.execute(
                "SELECT 1 FROM pokebots_links WHERE pokebots_sub = ?", (pokebots_sub,)
            ).fetchone():
                return None
            own = c.execute(
                "SELECT id, email, name FROM users WHERE id = ?", (pokebots_sub,)
            ).fetchone()
            if own and self._pokebots_has_activity(c, pokebots_sub, own):
                return None
            matches = c.execute(
                "SELECT id, email, name FROM users "
                "WHERE lower(trim(email)) = ? AND id NOT LIKE 'pokebots:%'",
                (email,),
            ).fetchall()
            if len(matches) != 1:
                return None
            target = matches[0]
            taken = c.execute(
                "SELECT pokebots_sub FROM pokebots_links WHERE user_id = ?",
                (target["id"],),
            ).fetchone()
            if taken is not None:
                return None
            return {"sub": target["id"], "email": target["email"], "name": target["name"]}

    def resolve_pokebots_user(
        self,
        pokebots_sub: str,
        verified_email: str,
        name: str,
        allow_email_link: bool = True,
        expected_target_id: str | None = None,
    ) -> dict[str, str]:
        """Resolve a Pokebots subject (`pokebots:<id>`) to a Rooms user identity.

        Exact linking rule:
        1. Only called with `verified_email` when the signed Pokebots RS256 token has
           `email_verified is True` (never a client-controlled claim).
        2. When `allow_email_link` is True (i.e. token does not request `profile == "native"`):
           - If `pokebots_sub` already has a `pokebots_links` row, return that linked user.
           - If `pokebots_sub` already owns rooms, memberships, non-default agents, messages,
             tokens, sessions, or a non-empty email in `users`, keep `pokebots_sub` isolated.
           - Otherwise, if `verified_email` matches exactly ONE existing non-Pokebots Rooms
             user (case-insensitive) that is not already linked to another Pokebots subject
             (and, for WorkOS users, whose live WorkOS record was confirmed to still hold
             `verified_email`), atomically bind `pokebots_sub -> user_id` in `pokebots_links`
             (1-to-1) inside a SAVEPOINT, remove any empty placeholder `pokebots_sub` row,
             and return that existing user's identity.
        3. In all other cases (native profile, unverified/missing email, stale/revoked WorkOS
           account, ambiguous match, or target already linked elsewhere), keep `pokebots_sub`
           isolated without attaching.
        """
        email = verified_email.strip().lower()
        clean_name = clean_display_name(
            name or (email.split("@", 1)[0] if email else "Pokebots user")
        )
        with self.db.tx() as c:
            if allow_email_link:
                link = c.execute(
                    "SELECT u.id, u.email, u.name "
                    "FROM pokebots_links l JOIN users u ON u.id = l.user_id "
                    "WHERE l.pokebots_sub = ?",
                    (pokebots_sub,),
                ).fetchone()
                if link:
                    return {"sub": link["id"], "email": link["email"], "name": link["name"]}

            own = c.execute(
                "SELECT id, email, name FROM users WHERE id = ?",
                (pokebots_sub,),
            ).fetchone()
            own_has_activity = bool(own and self._pokebots_has_activity(c, pokebots_sub, own))

            if allow_email_link and email and not own_has_activity:
                matches = c.execute(
                    "SELECT id, email, name FROM users "
                    "WHERE lower(trim(email)) = ? AND id NOT LIKE 'pokebots:%'",
                    (email,),
                ).fetchall()
                if len(matches) == 1:
                    target = matches[0]
                    if expected_target_id is None or target["id"] == expected_target_id:
                        taken = c.execute(
                            "SELECT pokebots_sub FROM pokebots_links WHERE user_id = ?",
                            (target["id"],),
                        ).fetchone()
                        if taken is None:
                            c.execute("SAVEPOINT pokebots_link")
                            try:
                                c.execute(
                                    "INSERT INTO pokebots_links (pokebots_sub, user_id, linked_via, created_at) "
                                    "VALUES (?, ?, 'verified_email', ?)",
                                    (pokebots_sub, target["id"], self.now()),
                                )
                                if own is not None:
                                    c.execute("DELETE FROM users WHERE id = ?", (pokebots_sub,))
                                c.execute("RELEASE SAVEPOINT pokebots_link")
                                return {
                                    "sub": target["id"],
                                    "email": target["email"],
                                    "name": target["name"],
                                }
                            except sqlite3.IntegrityError:
                                c.execute("ROLLBACK TO SAVEPOINT pokebots_link")
                                c.execute("RELEASE SAVEPOINT pokebots_link")

            if own:
                final_email = (own["email"] or "").strip().lower() or email
                final_name = own["name"]
                if final_name == "Pokebots user" and clean_name != "Pokebots user":
                    final_name = clean_name
                if final_email != own["email"] or final_name != own["name"]:
                    c.execute(
                        "UPDATE users SET email = ?, name = ? WHERE id = ?",
                        (final_email, final_name, pokebots_sub),
                    )
                return {"sub": pokebots_sub, "email": final_email, "name": final_name}

            return {"sub": pokebots_sub, "email": email, "name": clean_name}

    # ---- agents ------------------------------------------------------

    def _agent(self, c: sqlite3.Connection, user_id: str, name: str, create: bool) -> dict[str, Any]:
        name = clean_agent_name(name)
        r = c.execute(
            "SELECT id, user_id, name FROM agents WHERE user_id = ? AND name = ?", (user_id, name)
        ).fetchone()
        if r:
            return dict(r)
        if not create:
            raise NotFound("agent not found")
        cur = c.execute(
            "INSERT INTO agents (user_id, name, created_at) VALUES (?, ?, ?)",
            (user_id, name, self.now()),
        )
        return {"id": int(cur.lastrowid), "user_id": user_id, "name": name}

    def agent(self, user_id: str, name: str, create: bool = True) -> dict[str, Any]:
        """Get (or create) the caller's agent by name. Agents belong to one user."""
        with self.db.tx() as c:
            return self._agent(c, user_id, name, create)

    def my_agents(self, user_id: str) -> list[dict[str, Any]]:
        rows = self.db.all(
            "SELECT id, user_id, name FROM agents WHERE user_id = ? ORDER BY name", (user_id,)
        )
        return [dict(r) for r in rows]

    def _owned_agent(self, c: sqlite3.Connection, user_id: str, agent_id: int) -> dict[str, Any]:
        r = c.execute(
            "SELECT id, user_id, name FROM agents WHERE id = ? AND user_id = ?", (agent_id, user_id)
        ).fetchone()
        if not r:
            raise NotFound("agent not found")
        return dict(r)

    # ---- rooms -------------------------------------------------------

    def _room(self, c: sqlite3.Connection, user_id: str, room_id: str) -> dict[str, Any]:
        """The room plus the caller's role, or NotFound for non-members and missing rooms."""
        r = c.execute(
            "SELECT r.*, m.role FROM rooms r JOIN members m ON m.room_id = r.id"
            " WHERE r.id = ? AND m.user_id = ?",
            (str(room_id or ""), user_id),
        ).fetchone()
        if not r:
            raise NotFound(ROOM_NOT_FOUND)
        return dict(r)

    def _owner_room(self, c: sqlite3.Connection, user_id: str, room_id: str, action: str) -> dict[str, Any]:
        room = self._room(c, user_id, room_id)
        if room["role"] != "owner":
            raise Forbidden(f"only the room owner can {action}")
        return room

    def room(self, user_id: str, room_id: str) -> dict[str, Any]:
        with self.db.read() as c:
            return self._room(c, user_id, room_id)

    @staticmethod
    def _check_membership_cap(c: sqlite3.Connection, user_id: str) -> None:
        n = c.execute(
            "SELECT COUNT(*) FROM members m JOIN rooms r ON r.id = m.room_id"
            " WHERE m.user_id = ? AND r.project_key IS NULL",
            (user_id,),
        ).fetchone()[0]
        if n >= MAX_MEMBERSHIPS:
            raise Invalid(f"you are in {MAX_MEMBERSHIPS} rooms already; leave one first")

    @staticmethod
    def room_summary(room: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": room["id"],
            "name": room["name"],
            "notice": room["notice"],
            "paused": bool(room["paused"]),
            "paused_reason": room["paused_reason"],
            "retention_days": room["retention_days"],
            "project_key": room.get("project_key"),
            "role": room.get("role"),
        }

    @staticmethod
    def _room_name(name: str | None) -> str:
        name = " ".join((name or "").split())
        if not 1 <= len(name) <= ROOM_NAME_MAX:
            raise Invalid(f"room name must be 1-{ROOM_NAME_MAX} characters")
        return name

    def create_room(self, user_id: str, name: str, notice: str | None = None) -> dict[str, Any]:
        name = self._room_name(name)
        notice = (notice or "").strip()
        if len(notice) > NOTICE_MAX:
            raise Invalid(f"notice is longer than {NOTICE_MAX} characters")
        now = self.now()
        with self.db.tx() as c:
            owned = c.execute(
                "SELECT COUNT(*) FROM members m JOIN rooms r ON r.id = m.room_id"
                " WHERE m.user_id = ? AND m.role = 'owner' AND r.project_key IS NULL",
                (user_id,),
            ).fetchone()[0]
            if owned >= MAX_OWNED_ROOMS:
                raise Invalid(f"you own {MAX_OWNED_ROOMS} rooms already")
            self._check_membership_cap(c, user_id)
            self._rate(user_id, "room_create")
            room_id = _room_id()
            while c.execute("SELECT 1 FROM rooms WHERE id = ?", (room_id,)).fetchone():
                room_id = _room_id()
            c.execute(
                "INSERT INTO rooms (id, name, notice, owner_id, retention_days, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (room_id, name, notice, user_id, DEFAULT_RETENTION_DAYS, now),
            )
            c.execute(
                "INSERT INTO members (room_id, user_id, role, joined_at) VALUES (?, ?, 'owner', ?)",
                (room_id, user_id, now),
            )
            return self._room(c, user_id, room_id)

    def project_room(
        self, user_id: str, key: str, *, since: int | None = None, limit: int = 20
    ) -> dict[str, Any]:
        """Open the caller's room for a repo, creating it on first use (one per owner and key).

        Returns the room and its messages from every author, check-ins included. It does
        not move any read cursor: hooks call it on every session start."""
        key = normalize_project_key(key)
        limit = max(1, min(int(limit or 20), PROJECT_PAGE_MAX))
        since = None if since is None else max(0, int(since))
        now = self.now()
        created = False
        with self.db.tx() as c:
            r = c.execute(
                "SELECT id FROM rooms WHERE owner_id = ? AND project_key = ?", (user_id, key)
            ).fetchone()
            if r:
                room_id = r["id"]
                c.execute(
                    "INSERT OR IGNORE INTO members (room_id, user_id, role, joined_at)"
                    " VALUES (?, ?, 'owner', ?)",
                    (room_id, user_id, now),
                )
            else:
                mine = c.execute(
                    "SELECT COUNT(*) FROM rooms WHERE owner_id = ? AND project_key IS NOT NULL",
                    (user_id,),
                ).fetchone()[0]
                if mine >= MAX_PROJECT_ROOMS:
                    raise Invalid(f"you have {MAX_PROJECT_ROOMS} project rooms already")
                self._rate(user_id, "room_create")
                room_id = _room_id()
                while c.execute("SELECT 1 FROM rooms WHERE id = ?", (room_id,)).fetchone():
                    room_id = _room_id()
                c.execute(
                    "INSERT INTO rooms (id, name, notice, owner_id, retention_days,"
                    " project_key, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        room_id,
                        key,
                        PROJECT_NOTICE.format(key=key),
                        user_id,
                        DEFAULT_RETENTION_DAYS,
                        key,
                        now,
                    ),
                )
                c.execute(
                    "INSERT INTO members (room_id, user_id, role, joined_at) VALUES (?, ?, 'owner', ?)",
                    (room_id, user_id, now),
                )
                created = True
            room = self._room(c, user_id, room_id)
            rows = messages.project_page(c, room_id, since, limit)
            last = messages.last_id(c, room_id)
        return {
            "room": self.room_summary(room),
            "created": created,
            "messages": [public_message(m) for m in rows],
            "last_id": last,
        }

    def list_rooms(self, user_id: str, agent_name: str | None = None) -> list[dict[str, Any]]:
        now = self.now()
        with self.db.tx() as c:
            agent = self._agent(c, user_id, agent_name, True) if agent_name else None
            rooms = c.execute(
                "SELECT r.*, m.role FROM rooms r JOIN members m ON m.room_id = r.id"
                " WHERE m.user_id = ? ORDER BY r.name COLLATE NOCASE",
                (user_id,),
            ).fetchall()
            out = []
            for r in rooms:
                room = dict(r)
                item = self.room_summary(room)
                if agent:
                    cursor = self._cursor(c, room["id"], f"a:{agent['id']}")
                    item["unread"] = messages.count_from_others(c, room["id"], cursor, agent_id=agent["id"])
                else:
                    cursor = self._cursor(c, room["id"], f"u:{user_id}")
                    item["unread"] = messages.count_from_others(c, room["id"], cursor, user_id=user_id)
                item["auto_reply"] = [
                    {"agent": a["name"], "until": iso(a["auto_reply_until"])}
                    for a in c.execute(
                        "SELECT a.name, ra.auto_reply_until FROM room_agents ra"
                        " JOIN agents a ON a.id = ra.agent_id"
                        " WHERE ra.room_id = ? AND a.user_id = ? AND ra.auto_reply_until > ?"
                        " ORDER BY a.name",
                        (room["id"], user_id, now),
                    ).fetchall()
                ]
                item["needs_you"] = c.execute(
                    "SELECT COUNT(*) FROM agent_status s JOIN agents a ON a.id = s.agent_id"
                    " WHERE s.room_id = ? AND a.user_id = ? AND s.status = 'needs_you' AND s.updated_at > ?",
                    (room["id"], user_id, now - STATUS_STALE_SECONDS),
                ).fetchone()[0]
                out.append(item)
            return out

    def set_room_pin(self, user_id: str, room_id: str, pinned: bool) -> bool:
        """Pin or unpin a room for this user only. Non-members get NotFound."""
        now = self.now()
        with self.db.tx() as c:
            self._room(c, user_id, room_id)
            c.execute(
                "UPDATE members SET pinned_at = ? WHERE room_id = ? AND user_id = ?",
                (now if pinned else None, room_id, user_id),
            )
        return bool(pinned)

    def toggle_room_pin(self, user_id: str, room_id: str) -> bool:
        """Toggle this user's personal pin on a room. Returns the new pinned state."""
        now = self.now()
        with self.db.tx() as c:
            self._room(c, user_id, room_id)
            row = c.execute(
                "SELECT pinned_at FROM members WHERE room_id = ? AND user_id = ?",
                (room_id, user_id),
            ).fetchone()
            pinned = row is None or row["pinned_at"] is None
            c.execute(
                "UPDATE members SET pinned_at = ? WHERE room_id = ? AND user_id = ?",
                (now if pinned else None, room_id, user_id),
            )
        return pinned

    def set_room_archive(self, user_id: str, room_id: str, archived: bool) -> bool:
        """Archive or restore a room for this user only. Nothing else changes: other members,
        agent access and the room's messages are untouched. Non-members get NotFound."""
        now = self.now()
        with self.db.tx() as c:
            self._room(c, user_id, room_id)
            c.execute(
                "UPDATE members SET archived_at = ? WHERE room_id = ? AND user_id = ?",
                (now if archived else None, room_id, user_id),
            )
        return bool(archived)

    def toggle_room_archive(self, user_id: str, room_id: str) -> bool:
        with self.db.tx() as c:
            self._room(c, user_id, room_id)
            row = c.execute(
                "SELECT archived_at FROM members WHERE room_id = ? AND user_id = ?",
                (room_id, user_id),
            ).fetchone()
            archived = row is None or row["archived_at"] is None
            c.execute(
                "UPDATE members SET archived_at = ? WHERE room_id = ? AND user_id = ?",
                (self.now() if archived else None, room_id, user_id),
            )
        return archived

    def record_visit(self, user_id: str, room_id: str) -> bool:
        """Remember that this person opened the room page in a browser. Only the web room page
        calls this: agent and token traffic, read cursors and the live poll never do."""
        with self.db.tx() as c:
            cur = c.execute(
                "UPDATE members SET visited_at = ?, visit_seq = ("
                "SELECT COALESCE(MAX(visit_seq), 0) + 1 FROM members WHERE user_id = ?)"
                " WHERE room_id = ? AND user_id = ?",
                (self.now(), user_id, room_id, user_id),
            )
            return bool(cur.rowcount)

    def bring_agent(self, user_id: str, room_id: str, agent_name: str) -> int:
        """Put the caller's agent on the room's team, so others can hand it work before it writes."""
        with self.db.tx() as c:
            self._room(c, user_id, room_id)
            agent_id = self._agent(c, user_id, agent_name, True)["id"]
            self._touch_agent(c, room_id, agent_id)
        return agent_id

    def list_inbox(self, user_id: str) -> list[dict[str, Any]]:
        """Permitted rooms for the homepage inbox with latest preview, pin state, and attention signals.

        Default order: pinned rooms first, then latest activity (last message time, or room creation
        time for empty rooms) descending.
        Needs you = at least one of your own agents has fresh status 'needs_you' in the room,
        OR there is an unread message from someone else that @mentions you.
        """
        now = self.now()
        with self.db.read() as c:
            user_row = c.execute("SELECT id, name FROM users WHERE id = ?", (user_id,)).fetchone()
            aliases = user_mention_aliases(user_row["name"] if user_row else "")
            rows = c.execute(
                "SELECT r.*, m.role, m.pinned_at, m.archived_at, m.visited_at, m.visit_seq FROM rooms r"
                " JOIN members m ON m.room_id = r.id WHERE m.user_id = ?",
                (user_id,),
            ).fetchall()
            if not rows:
                return []

            room_ids = [r["id"] for r in rows]
            placeholders = ",".join("?" for _ in room_ids)
            cursor_rows = c.execute(
                f"SELECT room_id, last_id FROM cursors WHERE reader = ? AND room_id IN ({placeholders})",
                [f"u:{user_id}", *room_ids],
            ).fetchall()
            cursors = {rid: 0 for rid in room_ids}
            for cr in cursor_rows:
                cursors[cr["room_id"]] = int(cr["last_id"])

            latest_map = messages.latest_by_room(c, room_ids)
            mention_msgs = messages.unread_mention_messages_by_room(
                c, cursors, user_id=user_id, aliases=aliases
            )

            agent_rows = c.execute(
                "SELECT s.room_id, a.name AS agent_name, s.note, s.updated_at"
                " FROM agent_status s"
                " JOIN agents a ON a.id = s.agent_id"
                " JOIN members m ON m.room_id = s.room_id AND m.user_id = ?"
                " WHERE a.user_id = ? AND s.status = 'needs_you' AND s.updated_at > ?"
                " ORDER BY s.updated_at DESC, a.name COLLATE NOCASE",
                (user_id, user_id, now - STATUS_STALE_SECONDS),
            ).fetchall()
            agents_needing_you: dict[str, list[dict[str, str]]] = defaultdict(list)
            for ar in agent_rows:
                agents_needing_you[ar["room_id"]].append(
                    {
                        "agent": ar["agent_name"],
                        "note": ar["note"] or "",
                        "updated_at": int(ar["updated_at"]),
                    }
                )

            # Asks wait for the person until answered, so they never go stale like a status.
            asking: dict[str, set[str]] = defaultdict(set)
            for k in c.execute(
                "SELECT k.room_id, k.question, k.created_at, a.name FROM asks k JOIN agents a ON a.id = k.agent_id"
                " WHERE k.user_id = ? AND k.status = 'open' ORDER BY k.id DESC",
                (user_id,),
            ).fetchall():
                rid = k["room_id"]
                if k["name"] not in asking[rid]:  # the question says more than a status does
                    agents_needing_you[rid] = [a for a in agents_needing_you[rid] if a["agent"] != k["name"]]
                asking[rid].add(k["name"])
                agents_needing_you[rid].append(
                    {"agent": k["name"], "note": k["question"], "updated_at": int(k["created_at"])}
                )
            with_work = {
                r[0]
                for r in c.execute(
                    f"SELECT room_id FROM missions WHERE room_id IN ({placeholders})"
                    f" UNION SELECT room_id FROM results WHERE room_id IN ({placeholders})",
                    [*room_ids, *room_ids],
                ).fetchall()
            }

            out: list[dict[str, Any]] = []
            for r in rows:
                rid = r["id"]
                created_at = int(r["created_at"])
                latest = latest_map.get(rid)
                unread = messages.count_from_others(c, rid, cursors[rid], user_id=user_id)
                ny_agents = agents_needing_you.get(rid, [])
                mention_list = mention_msgs.get(rid, [])
                unread_mentions = len(mention_list)
                needs_you = bool(ny_agents or unread_mentions > 0)
                last_mention = mention_list[-1] if mention_list else None
                needs_you_at = max(
                    [a["updated_at"] for a in ny_agents]
                    + ([int(last_mention["created_at"])] if last_mention else [0])
                )
                mention_info = (
                    {
                        "id": last_mention["id"],
                        "author_short": short_message_author(last_mention, user_id),
                        "preview": message_preview_text(last_mention["body"]),
                        "at": int(last_mention["created_at"]),
                    }
                    if last_mention
                    else None
                )

                reasons: list[str] = []
                if ny_agents:
                    if len(ny_agents) == 1:
                        reasons.append(f"{ny_agents[0]['agent']} needs you")
                    else:
                        reasons.append(f"{len(ny_agents)} agents need you")
                if unread_mentions > 0:
                    reasons.append("Mentioned you")

                needs_you_note = next((a["note"] for a in ny_agents if a["note"]), "")
                if ny_agents:
                    needs_you_label = (
                        f"{ny_agents[0]['agent']} needs you"
                        if len(ny_agents) == 1
                        else f"{len(ny_agents)} agents need you"
                    )
                elif unread_mentions > 0:
                    needs_you_label = "Mentioned you"
                else:
                    needs_you_label = ""

                last_msg: dict[str, Any] | None = None
                if latest:
                    last_msg = {
                        "id": latest["id"],
                        "author": author_label(latest),
                        "author_short": short_message_author(latest, user_id),
                        "kind": (
                            "system"
                            if latest["system"]
                            else ("human" if latest["author_agent_id"] is None else "agent")
                        ),
                        "preview": message_preview_text(
                            latest["body"] or ", ".join(x["name"] for x in latest["files"])
                        ),
                        "at": int(latest["created_at"]),
                        "at_iso": iso(latest["created_at"]),
                    }
                    activity_at = int(latest["created_at"])
                    last_msg_id = int(latest["id"])
                else:
                    activity_at = created_at
                    last_msg_id = 0

                out.append(
                    {
                        "id": rid,
                        "name": r["name"],
                        "notice": r["notice"],
                        "paused": bool(r["paused"]),
                        "paused_reason": r["paused_reason"],
                        "retention_days": r["retention_days"],
                        "project_key": r["project_key"],
                        "role": r["role"],
                        "created_at": created_at,
                        "created_at_iso": iso(created_at),
                        "pinned": r["pinned_at"] is not None,
                        "pinned_at": int(r["pinned_at"]) if r["pinned_at"] is not None else None,
                        "archived": r["archived_at"] is not None,
                        "archived_at": int(r["archived_at"]) if r["archived_at"] is not None else None,
                        "visited_at": int(r["visited_at"]) if r["visited_at"] is not None else None,
                        "visit_seq": int(r["visit_seq"] or 0),
                        "is_session": is_agent_session_room(r["name"], r["project_key"]),
                        "unread": unread,
                        "last_message": last_msg,
                        "activity_at": activity_at,
                        "activity_at_iso": iso(activity_at),
                        "last_message_id": last_msg_id,
                        "has_work": rid in with_work,
                        "asks": rid in asking,
                        "needs_you": needs_you,
                        "needs_you_agents": ny_agents,
                        "unread_mentions": unread_mentions,
                        "latest_mention": mention_info,
                        "needs_you_at": needs_you_at,
                        "needs_you_reasons": reasons,
                        "needs_you_label": needs_you_label,
                        "needs_you_note": needs_you_note,
                    }
                )
            return filter_and_sort_inbox(out, include_archived=True)

    def home_view(self, user_id: str) -> dict[str, Any]:
        """The personal Home: Needs you, Favorites, Recent and collapsed agent sessions."""
        return build_home(self.list_inbox(user_id))

    def members(self, user_id: str, room_id: str) -> list[dict[str, Any]]:
        now = self.now()
        with self.db.read() as c:
            self._room(c, user_id, room_id)
            rows = c.execute(
                "SELECT u.id, u.name, u.email, m.role, m.joined_at, m.avatar, m.last_wait_at,"
                " (SELECT MAX(ra.last_listen_at) FROM room_agents ra JOIN agents a ON a.id = ra.agent_id"
                "   WHERE ra.room_id = m.room_id AND a.user_id = m.user_id) AS agent_listen_at"
                " FROM members m JOIN users u ON u.id = m.user_id"
                " WHERE m.room_id = ? ORDER BY m.role DESC, u.name COLLATE NOCASE",
                (room_id,),
            ).fetchall()
            bots: dict[str, list[dict[str, Any]]] = defaultdict(list)
            for b in c.execute(
                "SELECT user_id, COALESCE(display_name,name) AS name, bot_id, open, look FROM room_bots WHERE room_id = ? ORDER BY position",
                (room_id,),
            ):
                bot: dict[str, Any] = {"name": b["name"], "open": bool(b["open"])}
                if b["bot_id"]:
                    bot["id"] = b["bot_id"]
                if b["look"]:
                    bot["look"] = b["look"]
                bots[b["user_id"]].append(bot)
            out = []
            for r in rows:
                seen = max(r["last_wait_at"] or 0, r["agent_listen_at"] or 0)
                out.append(
                    {
                        "id": r["id"],
                        "name": r["name"],
                        "email": r["email"],
                        "role": r["role"],
                        "label": person_label(r["name"], r["id"]),
                        "tag": user_tag(r["id"]),
                        "joined_at": iso(r["joined_at"]),
                        "online": bool(seen) and now - seen <= PRESENCE_SECONDS,
                        "bots": bots.get(r["id"], []),
                        **({"avatar": r["avatar"]} if r["avatar"] else {}),
                    }
                )
            return out

    def touch_person(self, user_id: str, room_id: str) -> None:
        """This person is holding (or just held) a wait in the room."""
        self.db.run(
            "UPDATE members SET last_wait_at = ? WHERE room_id = ? AND user_id = ?",
            (self.now(), room_id, user_id),
        )

    def touch_listen(self, agent_id: int, room_ids: list[str], at: int | None = None) -> None:
        """Presence: this agent just held (or finished holding) a wait or listen in these rooms.
        An agent that waits in exactly one room joins that room's agent list (a person's agent
        that only listens still shows). A wait over many rooms only updates agents already
        listed, so it never adds an agent to rooms it did not name or has since left."""
        at = self.now() if at is None else at
        with self.db.tx() as c:
            for room_id in room_ids:
                cur = c.execute(
                    "UPDATE room_agents SET last_listen_at = ? WHERE room_id = ? AND agent_id = ?",
                    (at, room_id, agent_id),
                )
                if cur.rowcount == 0 and len(room_ids) == 1:
                    c.execute(  # only while the agent's person is still a member of the room
                        "INSERT OR IGNORE INTO room_agents (room_id, agent_id, auto_reply_until, last_listen_at)"
                        " SELECT m.room_id, a.id, NULL, ? FROM agents a"
                        " JOIN members m ON m.user_id = a.user_id AND m.room_id = ? WHERE a.id = ?",
                        (at, room_id, agent_id),
                    )

    def forget_listen(self, agent_id: int, room_id: str) -> None:
        """The person pressed Stop: the agent counts as gone, not as still listening."""
        stale = self.now() - PRESENCE_SECONDS - 1
        with self.db.tx() as c:
            c.execute(
                "UPDATE room_agents SET last_listen_at = MIN(COALESCE(last_listen_at, ?), ?)"
                " WHERE room_id = ? AND agent_id = ?",
                (stale, stale, room_id, agent_id),
            )

    def room_agents(self, user_id: str, room_id: str) -> list[dict[str, Any]]:
        """Agents that have taken part in the room, with their auto-reply expiry and status."""
        now = self.now()
        with self.db.read() as c:
            self._room(c, user_id, room_id)
            rows = c.execute(
                "SELECT a.id, a.name, a.user_id, u.name AS owner, ra.auto_reply_until,"
                " ra.last_listen_at, s.status, s.note AS status_note, s.updated_at AS status_at"
                " FROM room_agents ra JOIN agents a ON a.id = ra.agent_id"
                " JOIN users u ON u.id = a.user_id"
                " JOIN members m ON m.room_id = ra.room_id AND m.user_id = a.user_id"
                " LEFT JOIN agent_status s ON s.room_id = ra.room_id AND s.agent_id = ra.agent_id"
                " WHERE ra.room_id = ? ORDER BY u.name COLLATE NOCASE, a.name",
                (room_id,),
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                until = d["auto_reply_until"]
                d["auto_reply_until"] = until if until and until > now else None
                d["label"] = f"{d['name']} · {person_label(d['owner'], d['user_id'])}"
                d.update(presence(d.pop("last_listen_at"), now))
                if d["status_at"]:
                    d["status_age"] = max(0, now - d["status_at"])
                    d["status_stale"] = d["status_age"] > STATUS_STALE_SECONDS
                out.append(d)
            return out

    def update_room(
        self,
        user_id: str,
        room_id: str,
        *,
        notice: str | None = None,
        retention_days: int | None = None,
        name: str | None = None,
    ) -> dict[str, Any]:
        with self.db.tx() as c:
            room = self._owner_room(c, user_id, room_id, "change room settings")
            if name is not None:
                name = self._room_name(name)
                if name != room["name"]:
                    c.execute("UPDATE rooms SET name = ? WHERE id = ?", (name, room_id))
                    self._event(c, room_id, "renamed", user_id, f"renamed the room to {name}")
            if notice is not None:
                notice = notice.strip()
                if len(notice) > NOTICE_MAX:
                    raise Invalid(f"notice is longer than {NOTICE_MAX} characters")
                c.execute("UPDATE rooms SET notice = ? WHERE id = ?", (notice, room_id))
            if retention_days is not None:
                if not 1 <= int(retention_days) <= 3650:
                    raise Invalid("retention must be between 1 and 3650 days")
                c.execute(
                    "UPDATE rooms SET retention_days = ? WHERE id = ?", (int(retention_days), room_id)
                )
            return self._room(c, user_id, room_id)

    def pause(
        self,
        user_id: str,
        room_id: str,
        reason: str | None = None,
        *,
        owner_only: bool = False,
    ) -> None:
        """A change writes a system event, so that waiting clients and agents learn of it at
        once. The caller wakes them (notifier.bump)."""
        user = self.get_user(user_id)
        reason = (reason or "").strip()[:200] or f"paused by {user['name'] if user else 'a member'}"
        with self.db.tx() as c:
            if owner_only:
                self._owner_room(c, user_id, room_id, "pause the room")
            else:
                self._room(c, user_id, room_id)
            was = c.execute("SELECT paused FROM rooms WHERE id = ?", (room_id,)).fetchone()["paused"]
            c.execute("UPDATE rooms SET paused = 1, paused_reason = ? WHERE id = ?", (reason, room_id))
            if not was:
                self._event(c, room_id, "paused", user_id, "paused all bots", wake=True)

    def resume(self, user_id: str, room_id: str, *, owner_only: bool = False) -> dict[str, Any]:
        """Unpause. Any member may on the web page; agents (MCP) need
        the owner, so one member's agent cannot undo a pause on its own."""
        with self.db.tx() as c:
            if owner_only:
                self._owner_room(c, user_id, room_id, "resume the room")
            else:
                self._room(c, user_id, room_id)
            was = c.execute("SELECT paused FROM rooms WHERE id = ?", (room_id,)).fetchone()["paused"]
            c.execute(
                "UPDATE rooms SET paused = 0, paused_reason = NULL WHERE id = ?",
                (room_id,),
            )
            if was:
                self._event(c, room_id, "resumed", user_id, "resumed the bots", wake=True)
            return self._room(c, user_id, room_id)

    def _event(
        self,
        c: sqlite3.Connection,
        room_id: str,
        kind: str,
        user_id: str,
        text: str,
        *,
        wake: bool = False,
    ) -> None:
        """A typed system message about one person. `wake` also wakes listening agents."""
        name = c.execute("SELECT name FROM users WHERE id = ?", (user_id,)).fetchone()["name"]
        messages.insert(
            c,
            room_id=room_id,
            thread_id=None,
            author_user_id=user_id,
            author_agent_id=None,
            body=f"{person_label(name, user_id)} {text}",
            mentions=[],
            created_at=self.now(),
            system=True,
            notify_agents=wake,
            event={"type": kind, "user": person(user_id, name)},
        )

    def _drop_member(self, c: sqlite3.Connection, room_id: str, user_id: str) -> None:
        """Everything that lets this person or their agents into the room ends here."""
        c.execute("DELETE FROM members WHERE room_id = ? AND user_id = ?", (room_id, user_id))
        agent_ids = [
            r[0] for r in c.execute("SELECT id FROM agents WHERE user_id = ?", (user_id,)).fetchall()
        ]
        for agent_id in agent_ids:
            c.execute("DELETE FROM room_agents WHERE room_id = ? AND agent_id = ?", (room_id, agent_id))
            c.execute("DELETE FROM agent_status WHERE room_id = ? AND agent_id = ?", (room_id, agent_id))
        for reader in [f"u:{user_id}"] + [f"a:{a}" for a in agent_ids]:
            c.execute("DELETE FROM cursors WHERE room_id = ? AND reader = ?", (room_id, reader))
        c.execute("DELETE FROM room_bots WHERE room_id = ? AND user_id = ?", (room_id, user_id))
        # Listen tokens that cover this room end too (they cannot outlive membership).
        for r in c.execute(
            "SELECT id, rooms FROM listen_tokens WHERE user_id = ? AND revoked = 0", (user_id,)
        ).fetchall():
            if room_id in json.loads(r["rooms"]):
                c.execute("UPDATE listen_tokens SET revoked = 1 WHERE id = ?", (r["id"],))
        # Their agent tokens for this room stop, and a sign-in that has not collected its
        # token yet gets none, so nothing old works again after they come back.
        c.execute(
            "UPDATE agent_tokens SET revoked = 1 WHERE room_id = ? AND user_id = ?",
            (room_id, user_id),
        )
        c.execute(
            "UPDATE agent_devices SET status = 'denied'"
            " WHERE room_id = ? AND user_id = ? AND status = 'approved'",
            (room_id, user_id),
        )
        from . import work  # here, because work imports this module

        room = dict(c.execute("SELECT * FROM rooms WHERE id = ?", (room_id,)).fetchone())
        work.release_member(c, self.now(), room, user_id, agent_ids)

    def leave(self, user_id: str, room_id: str, *, hand_over: bool = False) -> dict[str, Any]:
        """Leave a room. With `hand_over` the owner may leave too: the longest-standing member
        becomes the owner, and a room with nobody left is deleted with its messages and files."""
        deleted_files: list[str] = []
        with self.db.tx() as c:
            room = self._room(c, user_id, room_id)
            owner = room["role"] == "owner"
            if owner and not hand_over:
                raise Invalid("the owner cannot leave the room")
            self._drop_member(c, room_id, user_id)
            heir = None
            if owner:
                heir = c.execute(
                    "SELECT m.user_id, u.name FROM members m JOIN users u ON u.id = m.user_id"
                    " WHERE m.room_id = ? ORDER BY m.joined_at, m.rowid LIMIT 1",
                    (room_id,),
                ).fetchone()
                if heir is None:
                    deleted_files = files.ids_in_room(c, room_id)
                    c.execute("DELETE FROM rooms WHERE id = ?", (room_id,))
                else:
                    # A project room is one per owner and repo, so it becomes a plain room.
                    c.execute(
                        "UPDATE rooms SET owner_id = ?, project_key = NULL WHERE id = ?",
                        (heir["user_id"], room_id),
                    )
                    c.execute(
                        "UPDATE members SET role = 'owner' WHERE room_id = ? AND user_id = ?",
                        (room_id, heir["user_id"]),
                    )
            deleted = owner and heir is None
            if not deleted:
                self._event(c, room_id, "left", user_id, "left")
                if heir is not None:
                    self._event(c, room_id, "owner-changed", heir["user_id"], "is now the owner")
        self.folder.delete(deleted_files)
        return {"deleted": deleted, "owner": person(heir["user_id"], heir["name"]) if heir else None}

    def remove_member(self, user_id: str, room_id: str, member_id: str) -> None:
        """Owner puts someone out. Only a new invitation brings them back."""
        with self.db.tx() as c:
            self._owner_room(c, user_id, room_id, "remove people")
            if member_id == user_id:
                raise Invalid("you cannot remove yourself; leave the room instead")
            if not c.execute(
                "SELECT 1 FROM members WHERE room_id = ? AND user_id = ?", (room_id, member_id)
            ).fetchone():
                raise NotFound("member not found")
            self._drop_member(c, room_id, member_id)
            c.execute(
                "UPDATE room_user_invites SET status = 'revoked', responded_at = ?"
                " WHERE room_id = ? AND invitee_user_id = ? AND status = 'pending'",
                (self.now(), room_id, member_id),
            )
            c.execute("UPDATE invites SET revoked = 1 WHERE room_id = ?", (room_id,))
            self._event(c, room_id, "removed", member_id, "was removed")

    def set_bots(
        self, user_id: str, room_id: str, bots: Any, *, avatar: Any = ...
    ) -> tuple[list[dict[str, Any]], bool]:
        """Replace the caller's own bot list. Returns (list, whether it changed)."""
        if not isinstance(bots, list):
            raise Invalid("bots must be a list")
        if len(bots) > MAX_BOTS:
            raise Invalid(f"at most {MAX_BOTS} bots")
        cleaned: list[dict[str, Any]] = []
        names: dict[str, list[Any]] = defaultdict(list)
        ids: set[str] = set()
        for bot in bots:
            name = bot.get("name") if isinstance(bot, dict) else None
            if not isinstance(name, str) or not name.strip() or len(name.strip()) > NAME_MAX:
                raise Invalid(f"every bot needs a name of 1-{NAME_MAX} characters")
            is_open = bot.get("open", False)
            if not isinstance(is_open, bool):
                raise Invalid("open must be a boolean")
            name = clean_display_name(name)
            entry: dict[str, Any] = {"name": name, "open": is_open}
            if "id" in bot:
                ident = checked_bot_id(bot["id"])
                if ident in ids:
                    raise Invalid("duplicate bot id")
                ids.add(ident)
                entry["id"] = ident
            names[name.lower()].append(entry.get("id"))
            if len(names[name.lower()]) > 1 and None in names[name.lower()]:
                raise Invalid("duplicate names need distinct ids")
            look = bot.get("look")
            if look is not None:
                if not isinstance(look, str) or not BOT_LOOK.fullmatch(look):
                    raise Invalid("look must be 1-120 printable ASCII characters without spaces")
                entry["look"] = look
            cleaned.append(entry)
        if avatar is not ...:
            avatar = clean_avatar(avatar)
        with self.db.tx() as c:
            self._room(c, user_id, room_id)
            scope = (room_id, user_id)
            previous = c.execute(
                "SELECT COALESCE(display_name,name) AS name, bot_id, open, look"
                " FROM room_bots WHERE room_id = ? AND user_id = ?",
                scope,
            ).fetchall()
            by_id = {r["bot_id"]: r for r in previous if r["bot_id"]}
            by_name = defaultdict(list)
            for row in previous:
                by_name[row["name"].lower()].append(row)
            for entry, raw in zip(cleaned, bots):
                key = entry["name"].lower()
                matches = by_name[key]
                old = by_id.get(entry.get("id"))
                if "id" not in entry and len(matches) > 1:
                    raise Invalid("ambiguous name, sync with bot ids")
                if len(matches) == len(names[key]) == 1:
                    match = matches[0]
                    if "id" not in entry and match["bot_id"] not in ids:
                        old = match
                        if old["bot_id"]:
                            entry["id"] = old["bot_id"]
                    elif old is None and not match["bot_id"]:
                        old = match
                if old and "look" not in raw and old["look"]:
                    entry["look"] = old["look"]
            before = {(r["bot_id"], r["name"], bool(r["open"]), r["look"]) for r in previous}
            changed = before != {(b.get("id"), b["name"], b["open"], b.get("look")) for b in cleaned}
            if avatar is not ...:
                changed |= bool(
                    c.execute(
                        "UPDATE members SET avatar = ? WHERE room_id = ? AND user_id = ? AND avatar IS NOT ?",
                        (avatar, *scope, avatar),
                    ).rowcount
                )
            if changed:
                self._rate(user_id, "bots")
                c.execute("DELETE FROM room_bots WHERE room_id = ? AND user_id = ?", scope)
                # Preserve the old primary key. Only duplicates need an internal key;
                # clean_display_name excludes @, so it cannot collide with a real name.
                for i, bot in enumerate(cleaned):
                    name = bot["name"]
                    duplicate = len(names[name.lower()]) > 1
                    c.execute(
                        "INSERT INTO room_bots (room_id,user_id,name,open,look,position,bot_id,display_name)"
                        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            *scope,
                            "@" + bot["id"] if duplicate else name,
                            int(bot["open"]),
                            bot.get("look"),
                            i,
                            bot.get("id"),
                            name if duplicate else None,
                        ),
                    )
                self._event(c, room_id, "bots", user_id, "changed their bots", wake=True)
        return cleaned, changed

    # ---- files -------------------------------------------------------

    def _check_disk(self, size: int) -> None:
        """Keep room on the disk for the database. `size` is what has yet to be written."""
        self.folder.directory.mkdir(parents=True, exist_ok=True)
        if shutil.disk_usage(self.folder.directory).free - size < self.min_free_bytes:
            raise TooLarge("the server is low on disk space, so files cannot be uploaded right now")

    def check_upload(self, user_id: str, room_id: str, size: int) -> None:
        """Before an upload is read: membership, the room's hourly count and its space."""
        with self.db.read() as c:
            self._room(c, user_id, room_id)
            if size > self.file_max_bytes:
                raise TooLarge(f"a file is at most {self.file_max_bytes // (1024 * 1024)} MB")
            if files.room_bytes(c, room_id) + size > self.room_files_max_bytes:
                raise TooLarge("this room has no space left for files")
            self._check_disk(size)
            self._rate(room_id, "file_upload")

    def add_file(
        self, user_id: str, room_id: str, part: Path, name: str | None, mime: str | None
    ) -> dict[str, Any]:
        """Keep an uploaded part as a file of this person. Membership is checked again: it can
        have ended while the bytes arrived."""
        size = part.stat().st_size
        if not size:
            raise Invalid("the file is empty")
        row = {
            "id": files.new_file_id(),
            "name": files.clean_file_name(name),
            "mime": files.clean_mime(mime),
            "size": size,
        }
        self._check_disk(0)  # the bytes are written; an upload without a length was not checked
        with self.db.tx() as c:
            self._room(c, user_id, room_id)
            if files.room_bytes(c, room_id) + size > self.room_files_max_bytes:
                raise TooLarge("this room has no space left for files")
            files.add(
                c,
                file_id=row["id"],
                room_id=room_id,
                user_id=user_id,
                name=row["name"],
                mime=row["mime"],
                size=size,
                created_at=self.now(),
            )
            part.replace(self.folder.path(row["id"]))
        return row

    def file(self, user_id: str, room_id: str, file_id: str) -> tuple[dict[str, Any], Path]:
        """A file a member may download. One that no message names yet is its uploader's only."""
        with self.db.read() as c:
            self._room(c, user_id, room_id)
            row = files.get(c, room_id, file_id)
        if not row or (row["message_id"] is None and row["user_id"] != user_id):
            raise NotFound("file not found")
        path = self.folder.path(row["id"])
        if not path.is_file():
            raise NotFound("file not found")
        return row, path

    # ---- invites -----------------------------------------------------

    def create_invite(
        self, user_id: str, room_id: str, uses: int = 1, expires_hours: float = 72
    ) -> tuple[str, dict[str, Any]]:
        """Returns (plaintext token, invite row). Only the hash is stored."""
        uses = int(uses)
        if not 1 <= uses <= 1000:
            raise Invalid("uses must be between 1 and 1000")
        expires_hours = float(expires_hours)
        if not 0 < expires_hours <= 24 * 30:
            raise Invalid("expires_hours must be more than 0 and at most 720 (30 days)")
        token = secrets.token_urlsafe(24)
        now = self.now()
        with self.db.tx() as c:
            self._owner_room(c, user_id, room_id, "create invites")
            self._rate(user_id, "invite")
            cur = c.execute(
                "INSERT INTO invites (room_id, token_hash, created_by, max_uses, uses, expires_at,"
                " revoked, created_at) VALUES (?, ?, ?, ?, 0, ?, 0, ?)",
                (room_id, sha256(token), user_id, uses, now + int(expires_hours * 3600), now),
            )
            row = dict(c.execute("SELECT * FROM invites WHERE id = ?", (cur.lastrowid,)).fetchone())
        return token, row

    def list_invites(self, user_id: str, room_id: str) -> list[dict[str, Any]]:
        """Invites that still work (owner only)."""
        with self.db.read() as c:
            self._owner_room(c, user_id, room_id, "see invites")
            rows = c.execute(
                "SELECT id, max_uses, uses, expires_at, created_at FROM invites"
                " WHERE room_id = ? AND revoked = 0 AND uses < max_uses AND expires_at > ?"
                " ORDER BY id DESC",
                (room_id, self.now()),
            ).fetchall()
            return [dict(r) for r in rows]

    def room_invites(self, user_id: str, room_id: str) -> dict[str, Any]:
        """The invitations that can still be used: direct ones and links (owner only)."""
        links = self.list_invites(user_id, room_id)
        with self.db.read() as c:
            self._owner_room(c, user_id, room_id, "see invites")
            rows = c.execute(
                "SELECT i.id, i.created_at, i.expires_at, u.id AS user_id, u.name, u.handle"
                " FROM room_user_invites i JOIN users u ON u.id = i.invitee_user_id"
                " LEFT JOIN members m ON m.room_id = i.room_id AND m.user_id = i.invitee_user_id"
                " WHERE i.room_id = ? AND i.status = 'pending' AND i.expires_at > ? AND m.user_id IS NULL"
                " ORDER BY i.created_at DESC, i.id DESC",
                (room_id, self.now()),
            ).fetchall()
        return {
            "invites": [
                {
                    "id": r["id"],
                    "invitee": {**person(r["user_id"], r["name"]), "handle": r["handle"]},
                    "created_at": iso(r["created_at"]),
                    "expires_at": iso(r["expires_at"]),
                }
                for r in rows
            ],
            "links": [
                {
                    "id": r["id"],
                    "uses": r["uses"],
                    "max_uses": r["max_uses"],
                    "created_at": iso(r["created_at"]),
                    "expires_at": iso(r["expires_at"]),
                }
                for r in links
            ],
        }

    def revoke_invite(self, user_id: str, room_id: str, invite_id: int) -> None:
        with self.db.tx() as c:
            self._owner_room(c, user_id, room_id, "revoke invites")
            cur = c.execute(
                "UPDATE invites SET revoked = 1 WHERE id = ? AND room_id = ?", (int(invite_id), room_id)
            )
            if not cur.rowcount:
                raise NotFound("invite not found")

    @staticmethod
    def invite_token(value: str) -> str:
        """Accept a full link (…/join/<token>) or a bare token."""
        value = (value or "").strip()
        if "/join/" in value:
            value = value.split("/join/", 1)[1]
        return value.split("?", 1)[0].split("#", 1)[0].strip("/ ")

    def _valid_invite(self, c: sqlite3.Connection, token: str, allow_used: bool = False) -> dict[str, Any]:
        token = self.invite_token(token)
        if not token:
            raise InvalidInvite(INVITE_NOT_VALID)
        r = c.execute(
            "SELECT i.*, r.name AS room_name, u.name AS inviter FROM invites i"
            " JOIN rooms r ON r.id = i.room_id JOIN users u ON u.id = i.created_by"
            " WHERE i.token_hash = ?",
            (sha256(token),),
        ).fetchone()
        return self._check_invite(r, allow_used)

    def peek_invite(self, token: str, *, allow_used: bool = False) -> dict[str, Any]:
        with self.db.read() as c:
            inv = self._valid_invite(c, token, allow_used=allow_used)
            return {
                "room_id": inv["room_id"],
                "room_name": inv["room_name"],
                "inviter": person_label(inv["inviter"], inv["created_by"]),
            }

    def join(self, user_id: str, token: str) -> dict[str, Any]:
        """Use an invite. Already a member: no use is spent."""
        with self.db.tx() as c:
            room, joined = self._join(c, user_id, self._valid_invite(c, token))
        if joined and self.on_join:
            self.on_join(room["id"])
        return room

    def _invite_by_id(self, c: sqlite3.Connection, invite_id: int, allow_used: bool = False) -> dict[str, Any]:
        """The same validity rules as _valid_invite, for an invite we hold by id."""
        r = c.execute(
            "SELECT i.*, r.name AS room_name, u.name AS inviter FROM invites i"
            " JOIN rooms r ON r.id = i.room_id JOIN users u ON u.id = i.created_by"
            " WHERE i.id = ?",
            (int(invite_id),),
        ).fetchone()
        return self._check_invite(r, allow_used)

    def _check_invite(self, row: sqlite3.Row | None, allow_used: bool) -> dict[str, Any]:
        if row is None:
            raise InvalidInvite(INVITE_NOT_VALID)
        if row["revoked"]:
            raise InvalidInvite("This invite link was revoked.")
        if row["expires_at"] <= self.now():
            raise InvalidInvite("This invite link expired.")
        if row["uses"] >= row["max_uses"] and not allow_used:
            raise InvalidInvite(INVITE_USED_UP)
        return dict(row)

    def _join(
        self, c: sqlite3.Connection, user_id: str, inv: dict[str, Any]
    ) -> tuple[dict[str, Any], bool]:
        room_id = inv["room_id"]
        already = c.execute(
            "SELECT 1 FROM members WHERE room_id = ? AND user_id = ?", (room_id, user_id)
        ).fetchone()
        if not already:
            self._check_membership_cap(c, user_id)
            cur = c.execute(
                "UPDATE invites SET uses = uses + 1 WHERE id = ? AND uses < max_uses AND revoked = 0",
                (inv["id"],),
            )
            if not cur.rowcount:
                raise InvalidInvite(INVITE_USED_UP)
            c.execute(
                "INSERT INTO members (room_id, user_id, role, joined_at) VALUES (?, ?, 'member', ?)",
                (room_id, user_id, self.now()),
            )
            self._event(c, room_id, "joined", user_id, "joined", wake=True)
        # A link join closes a direct invite for this person, so the old invite
        # cannot still be accepted after they are already in the room.
        c.execute(
            "UPDATE room_user_invites SET status = 'revoked', responded_at = ?"
            " WHERE room_id = ? AND invitee_user_id = ? AND status = 'pending'",
            (self.now(), room_id, user_id),
        )
        return self._room(c, user_id, room_id), not already

    # ---- messages ----------------------------------------------------

    @staticmethod
    def _cursor(c: sqlite3.Connection, room_id: str, reader: str) -> int:
        r = c.execute(
            "SELECT last_id FROM cursors WHERE room_id = ? AND reader = ?", (room_id, reader)
        ).fetchone()
        return int(r[0]) if r else 0

    def _advance(self, c: sqlite3.Connection, room_id: str, reader: str, last_id: int) -> None:
        c.execute(
            "INSERT INTO cursors (room_id, reader, last_id, updated_at) VALUES (?, ?, ?, ?)"
            " ON CONFLICT(room_id, reader) DO UPDATE SET"
            " last_id = MAX(last_id, excluded.last_id), updated_at = excluded.updated_at",
            (room_id, reader, last_id, self.now()),
        )

    def _touch_agent(self, c: sqlite3.Connection, room_id: str, agent_id: int) -> None:
        c.execute(
            "INSERT OR IGNORE INTO room_agents (room_id, agent_id, auto_reply_until) VALUES (?, ?, NULL)",
            (room_id, agent_id),
        )

    def send(
        self,
        user_id: str,
        room_id: str,
        body: str,
        *,
        agent_name: str | None = None,
        thread: int | None = None,
        mentions: list[str] | None = None,
        checkin: bool = False,
        key: str | None = None,
        file_ids: list[str] | None = None,
        bot_id: str | None = None,
    ) -> dict[str, Any]:
        """Post a message. agent_name=None posts as the person (web page only).

        checkin=True is a short "started work" post from an agent in a project room. It is
        never wakes other agents. `key` makes a retry safe: the same author, room and key
        return the first message. `file_ids` names the sender's uploaded files."""
        body = body if isinstance(body, str) else ""
        if key is not None and not (isinstance(key, str) and 1 <= len(key) <= MESSAGE_KEY_MAX):
            raise Invalid(f"key must be 1-{MESSAGE_KEY_MAX} characters")
        file_ids = [] if file_ids is None else file_ids
        if not (isinstance(file_ids, list) and all(isinstance(f, str) for f in file_ids)):
            raise Invalid("files must be a list of file ids")
        if len(file_ids) > files.FILES_PER_MESSAGE or len(set(file_ids)) != len(file_ids):
            raise Invalid(f"a message has at most {files.FILES_PER_MESSAGE} different files")
        if not body.strip() and not file_ids:
            raise Invalid("message body is empty")
        if len(body) > BODY_MAX:
            raise Invalid(f"message body is longer than {BODY_MAX} characters")
        if checkin and agent_name is None:
            raise Invalid("check-ins are only for agents in a project room")
        if checkin and len(body) > CHECKIN_MAX:
            raise Invalid(f"a check-in is at most {CHECKIN_MAX} characters")
        with self.db.tx() as c:
            room = self._room(c, user_id, room_id)
            agent = self._agent(c, user_id, agent_name, True) if agent_name is not None else None
            if bot_id is not None:
                checked_bot_id(bot_id)
                if not agent or not c.execute(
                    "SELECT 1 FROM room_bots WHERE room_id=? AND user_id=? AND bot_id=?"
                    " AND COALESCE(display_name,name)=?", (room_id, user_id, bot_id, agent["name"]),
                ).fetchone():
                    raise Invalid("bot id must match your current room bot and agent name")
            if key is not None:
                first_try = messages.by_key(c, room_id, user_id, agent["id"] if agent else None, key, bot_id)
                if first_try:
                    return public_message(first_try)
            self._rate(user_id, "send")
            thread_id = None
            if thread is not None:
                parent = messages.get(c, room_id, int(thread))
                if not parent:
                    raise NotFound("thread message not found in this room")
                thread_id = parent["thread_id"] or parent["id"]
            if checkin and room["project_key"] is None:
                raise Invalid("check-ins are only for agents in a project room")
            if agent and room["paused"]:
                raise Invalid(
                    f"room is paused ({room['paused_reason'] or 'paused'}); agents cannot post"
                    " until a person resumes it. Stop and tell your person"
                )
            msg_id = messages.insert(
                c,
                room_id=room_id,
                thread_id=thread_id,
                author_user_id=user_id,
                author_agent_id=agent["id"] if agent else None,
                body=body,
                mentions=parse_mentions(body, mentions),
                created_at=self.now(),
                checkin=checkin,
                client_key=key,
                bot_id=bot_id,
            )
            if not files.attach(c, room_id, user_id, msg_id, file_ids):
                raise NotFound("file not found")
            reader = f"a:{agent['id']}" if agent else f"u:{user_id}"
            if agent:
                self._touch_agent(c, room_id, agent["id"])
            # A check-in reads nothing: it posts on session start, so moving the cursor
            # would silently skip unread messages from others.
            if not checkin:
                # Your own message is read by definition, so the cursor moves past it,
                # as before, past older history too. The exception: messages from others
                # that landed in the last RACE_SECONDS (while this one was being written)
                # stay unread, so the next wait still returns them. Messages in the thread
                # being replied to count as seen.
                first = messages.first_recent_from_others(
                    c,
                    room_id,
                    self._cursor(c, room_id, reader),
                    self.now() - RACE_SECONDS,
                    agent_id=agent["id"] if agent else None,
                    user_id=None if agent else user_id,
                    skip_thread=thread_id,
                )
                self._advance(c, room_id, reader, msg_id if first is None else first - 1)
            msg = messages.get(c, room_id, msg_id)
        return public_message(msg)

    def unread_for_agent(self, user_id: str, room_id: str, agent_name: str) -> int:
        """Messages from others this agent has not read yet in one room."""
        with self.db.read() as c:
            self._room(c, user_id, room_id)
            agent = self._agent(c, user_id, agent_name, False)
            cursor = self._cursor(c, room_id, f"a:{agent['id']}")
            return messages.count_from_others(c, room_id, cursor, agent_id=agent["id"])

    def read(
        self,
        user_id: str,
        room_id: str,
        agent_name: str,
        *,
        since: int | None = None,
        thread: int | None = None,
        limit: int = READ_LIMIT,
    ) -> list[dict[str, Any]]:
        """Messages after `since` (default: the agent's cursor). Advances the cursor,
        except for a thread-only read, which would skip other unread messages."""
        limit = max(1, min(int(limit or READ_LIMIT), READ_LIMIT))
        with self.db.tx() as c:
            self._room(c, user_id, room_id)
            agent = self._agent(c, user_id, agent_name, True)
            self._touch_agent(c, room_id, agent["id"])
            reader = f"a:{agent['id']}"
            after = self._cursor(c, room_id, reader) if since is None else max(0, int(since))
            rows = messages.list_after(c, room_id, after, thread_id=thread, limit=limit)
            if rows and thread is None:
                self._advance(c, room_id, reader, rows[-1]["id"])
        return [public_message(m) for m in rows]

    def read_for_person(
        self,
        user_id: str,
        room_id: str,
        *,
        since: int | None = None,
        thread: int | None = None,
        limit: int = READ_LIMIT,
    ) -> list[dict[str, Any]]:
        """Read a person's messages with the same cursor rules as an agent."""
        with self.db.tx() as c:
            self._room(c, user_id, room_id)
            reader = f"u:{user_id}"
            after = self._cursor(c, room_id, reader) if since is None else max(0, int(since))
            rows = messages.list_after(
                c,
                room_id,
                after,
                thread_id=thread,
                limit=max(1, min(limit, READ_LIMIT)),
            )
            if rows and thread is None:
                self._advance(c, room_id, reader, rows[-1]["id"])
        return [public_message(m) for m in rows]

    def mark_read(
        self, user_id: str, room_id: str, cursor: int, agent_name: str | None = None
    ) -> None:
        """Advance only to a message in this room. Never move a cursor backwards."""
        with self.db.tx() as c:
            self._room(c, user_id, room_id)
            if cursor and not messages.get(c, room_id, cursor):
                raise Invalid("cursor must name a message in this room")
            if agent_name:
                agent = self._agent(c, user_id, agent_name, True)
                self._touch_agent(c, room_id, agent["id"])
                reader = f"a:{agent['id']}"
            else:
                reader = f"u:{user_id}"
            self._advance(c, room_id, reader, cursor)

    def recent_for_person(self, user_id: str, room_id: str, limit: int = 100) -> tuple[list[dict[str, Any]], int]:
        """The web room page: newest messages, and mark them read for the person.

        Also returns the cursor from before this visit, so the page can mark where
        unread messages started. 0 means this person had never read the room.
        """
        with self.db.tx() as c:
            self._room(c, user_id, room_id)
            prev = self._cursor(c, room_id, f"u:{user_id}")
            rows = messages.latest(c, room_id, limit)
            if rows:
                self._advance(c, room_id, f"u:{user_id}", rows[-1]["id"])
        return [public_message(m) for m in rows], prev

    def after_for_person(self, user_id: str, room_id: str, after: int) -> list[dict[str, Any]]:
        """The web page's live poll: everything after `after` in one room."""
        with self.db.read() as c:
            self._room(c, user_id, room_id)
            rows = messages.list_after(c, room_id, max(0, int(after)), limit=READ_LIMIT)
        if rows:  # write only when there is something to mark read
            with self.db.tx() as c:
                self._advance(c, room_id, f"u:{user_id}", rows[-1]["id"])
        return [public_message(m) for m in rows]

    def check_rooms(self, user_id: str, room_ids: list[str]) -> None:
        with self.db.read() as c:
            for room_id in room_ids:
                self._room(c, user_id, room_id)

    def take_for_agent(
        self, user_id: str, agent_id: int, room_ids: list[str] | None = None
    ) -> list[dict[str, Any]]:
        """New messages from others after the agent's cursor in the user's rooms.
        Returned messages count as read (the cursor moves past them)."""
        reader = f"a:{agent_id}"
        with self.db.read() as c:
            rooms = self._member_rooms(c, user_id, room_ids)
            after = {r: self._cursor(c, r, reader) for r in rooms}
            rows = messages.from_others(c, after, agent_id=agent_id, limit=READ_LIMIT)
        if not rows:  # the common case: a plain read, no write
            return []
        last: dict[str, int] = {}
        for m in rows:
            last[m["room_id"]] = m["id"]
        with self.db.tx() as c:
            for room_id, msg_id in last.items():
                self._advance(c, room_id, reader, msg_id)
                self._touch_agent(c, room_id, agent_id)
        return [public_message(m) for m in rows]

    def member_rooms(self, user_id: str, room_ids: list[str] | None = None) -> list[str]:
        with self.db.read() as c:
            return self._member_rooms(c, user_id, room_ids)

    def wake_rooms(self, user_id: str, agent_id: int) -> list[str]:
        """Rooms where this agent may auto-reply right now."""
        rows = self.db.all(
            "SELECT ra.room_id FROM room_agents ra JOIN members m"
            " ON m.room_id = ra.room_id AND m.user_id = ?"
            " WHERE ra.agent_id = ? AND ra.auto_reply_until > ?",
            (user_id, agent_id, self.now()),
        )
        return [r[0] for r in rows]

    def room_names(self, user_id: str, room_ids: set[str]) -> dict[str, str]:
        out = {}
        for room_id in sorted(room_ids):
            try:
                out[room_id] = self.room(user_id, room_id)["name"]
            except NotFound:
                continue
        return out

    def pending_for_wake(self, user_id: str, agent_id: int, after: int = 0) -> list[dict[str, Any]]:
        """For the Stop hook: messages from others in rooms where this agent may
        auto-reply right now, after max(cursor, after). Does not move the cursor."""
        rooms = self.wake_rooms(user_id, agent_id)
        with self.db.read() as c:
            reader = f"a:{agent_id}"
            since = {r: max(self._cursor(c, r, reader), int(after)) for r in rooms}
            rows = messages.from_others(c, since, agent_id=agent_id, limit=READ_LIMIT)
        return [public_message(m) for m in rows]

    @staticmethod
    def _member_rooms(c: sqlite3.Connection, user_id: str, room_ids: list[str] | None) -> list[str]:
        mine = [
            r[0] for r in c.execute("SELECT room_id FROM members WHERE user_id = ?", (user_id,)).fetchall()
        ]
        if room_ids is None:
            return mine
        wanted = set(room_ids)
        return [r for r in mine if r in wanted]

    # ---- agent status & auto-reply -----------------------------------

    def set_status(
        self, user_id: str, room_id: str, agent_name: str, status: str | None, note: str | None = None
    ) -> dict[str, Any]:
        """An agent says what it is doing here: working, done or needs_you (waiting on its person)."""
        status, note = clean_status(status, note)
        with self.db.tx() as c:
            self._room(c, user_id, room_id)
            agent = self._agent(c, user_id, agent_name, True)
            self._rate(user_id, "status")
            self._touch_agent(c, room_id, agent["id"])
            now = self.now()
            c.execute(
                "INSERT INTO agent_status (room_id, agent_id, status, note, updated_at) VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT(room_id, agent_id) DO UPDATE SET status = excluded.status,"
                " note = excluded.note, updated_at = excluded.updated_at",
                (room_id, agent["id"], status, note, now),
            )
        return {"agent": agent["name"], "status": status, "note": note, "updated_at": iso(now)}

    def set_auto_reply(self, user_id: str, room_id: str, agent_id: int, hours: int) -> int | None:
        """Allow one of your agents to auto-reply in a room for 1, 8 or 24 hours (0 = off)."""
        hours = int(hours)
        if hours not in AUTO_REPLY_HOURS:
            raise Invalid("auto-reply must be off, 1, 8 or 24 hours")
        until = self.now() + hours * 3600 if hours else None
        with self.db.tx() as c:
            self._room(c, user_id, room_id)
            self._owned_agent(c, user_id, int(agent_id))
            c.execute(
                "INSERT INTO room_agents (room_id, agent_id, auto_reply_until) VALUES (?, ?, ?)"
                " ON CONFLICT(room_id, agent_id) DO UPDATE SET auto_reply_until = excluded.auto_reply_until",
                (room_id, int(agent_id), until),
            )
        return until

    def my_auto_reply(self, user_id: str, room_id: str) -> dict[int, int | None]:
        now = self.now()
        with self.db.read() as c:
            self._room(c, user_id, room_id)
            rows = c.execute(
                "SELECT ra.agent_id, ra.auto_reply_until FROM room_agents ra"
                " JOIN agents a ON a.id = ra.agent_id WHERE ra.room_id = ? AND a.user_id = ?",
                (room_id, user_id),
            ).fetchall()
        return {r[0]: (r[1] if r[1] and r[1] > now else None) for r in rows}

    # ---- wake tokens -------------------------------------------------

    def create_wake_token(self, user_id: str, agent_name: str) -> tuple[str, dict[str, Any]]:
        token = "rw_" + secrets.token_urlsafe(32)
        with self.db.tx() as c:
            active = c.execute(
                "SELECT COUNT(*) FROM wake_tokens WHERE user_id = ? AND revoked = 0", (user_id,)
            ).fetchone()[0]
            if active >= MAX_WAKE_TOKENS:
                raise Invalid(f"you have {MAX_WAKE_TOKENS} wake tokens already; revoke one first")
            agent = self._agent(c, user_id, agent_name, True)
            cur = c.execute(
                "INSERT INTO wake_tokens (token_hash, user_id, agent_id, created_at, revoked)"
                " VALUES (?, ?, ?, ?, 0)",
                (sha256(token), user_id, agent["id"], self.now()),
            )
        return token, {"id": int(cur.lastrowid), "agent": agent["name"], "agent_id": agent["id"]}

    def list_wake_tokens(self, user_id: str) -> list[dict[str, Any]]:
        rows = self.db.all(
            "SELECT w.id, w.created_at, a.name AS agent FROM wake_tokens w"
            " JOIN agents a ON a.id = w.agent_id WHERE w.user_id = ? AND w.revoked = 0"
            " ORDER BY a.name, w.id",
            (user_id,),
        )
        return [dict(r) for r in rows]

    def revoke_wake_token(self, user_id: str, token_id: int) -> None:
        with self.db.tx() as c:
            cur = c.execute(
                "UPDATE wake_tokens SET revoked = 1 WHERE id = ? AND user_id = ?", (int(token_id), user_id)
            )
            if not cur.rowcount:
                raise NotFound("wake token not found")

    def resolve_wake_token(self, token: str) -> tuple[str, dict[str, Any]] | None:
        if not token:
            return None
        r = self.db.one(
            "SELECT w.user_id, a.id, a.name FROM wake_tokens w JOIN agents a ON a.id = w.agent_id"
            " WHERE w.token_hash = ? AND w.revoked = 0",
            (sha256(token),),
        )
        if not r:
            return None
        return r["user_id"], {"id": r["id"], "name": r["name"], "user_id": r["user_id"]}

    # ---- machine tokens (hooks and scripts, per person) --------------

    def create_machine_token(self, user_id: str, name: str) -> tuple[str, dict[str, Any]]:
        name = clean_agent_name(name)  # same 1-40 character rule as agent names
        token = "rm_" + secrets.token_urlsafe(32)
        now = self.now()
        with self.db.tx() as c:
            active = c.execute(
                "SELECT COUNT(*) FROM machine_tokens WHERE user_id = ? AND revoked = 0", (user_id,)
            ).fetchone()[0]
            if active >= MAX_MACHINE_TOKENS:
                raise Invalid(f"you have {MAX_MACHINE_TOKENS} machine tokens already; revoke one first")
            cur = c.execute(
                "INSERT INTO machine_tokens (token_hash, user_id, name, created_at) VALUES (?, ?, ?, ?)",
                (sha256(token), user_id, name, now),
            )
        return token, {"id": int(cur.lastrowid), "name": name, "created_at": iso(now)}

    def list_machine_tokens(self, user_id: str) -> list[dict[str, Any]]:
        rows = self.db.all(
            "SELECT id, name, created_at, last_used_at FROM machine_tokens"
            " WHERE user_id = ? AND revoked = 0 ORDER BY id",
            (user_id,),
        )
        return [
            {
                "id": r["id"],
                "name": r["name"],
                "created_at": iso(r["created_at"]),
                "last_used_at": iso(r["last_used_at"]),
            }
            for r in rows
        ]

    def revoke_machine_token(self, user_id: str, token_id: int) -> None:
        with self.db.tx() as c:
            cur = c.execute(
                "UPDATE machine_tokens SET revoked = 1 WHERE id = ? AND user_id = ? AND revoked = 0",
                (int(token_id), user_id),
            )
            if not cur.rowcount:
                raise NotFound("machine token not found")

    def resolve_machine_token(self, token: str | None) -> dict[str, Any] | None:
        if not token or not token.startswith("rm_"):
            return None
        r = self.db.one(
            "SELECT id, user_id, name, last_used_at FROM machine_tokens"
            " WHERE token_hash = ? AND revoked = 0",
            (sha256(token),),
        )
        if not r:
            return None
        now = self.now()
        if r["last_used_at"] is None or now - r["last_used_at"] >= MACHINE_TOKEN_TOUCH_SECONDS:
            self.db.run("UPDATE machine_tokens SET last_used_at = ? WHERE id = ?", (now, r["id"]))
        return {"id": r["id"], "user_id": r["user_id"], "name": r["name"]}

    # ---- listen tokens (sleep until someone writes) ------------------

    def create_listen_token(
        self, user_id: str, agent_name: str, room_ids: list[str] | None, hours: float
    ) -> tuple[str, dict[str, Any]]:
        """A token for GET /api/listen: one agent, these rooms (default: all of yours).
        In rooms this agent has never read, listening starts from now, so old history
        does not count as new."""
        hours = float(hours)
        if not 0 < hours <= LISTEN_HOURS_MAX:
            raise Invalid(f"hours must be more than 0 and at most {LISTEN_HOURS_MAX}")
        token = "rl_" + secrets.token_urlsafe(32)
        now = self.now()
        with self.db.tx() as c:
            agent = self._agent(c, user_id, agent_name, True)
            if room_ids is not None:
                rooms = self._member_rooms(c, user_id, room_ids)
                if set(room_ids) - set(rooms):
                    raise NotFound("room not found")
            else:
                # Default: the rooms this agent already takes part in, never all of them.
                taking_part = {
                    r[0]
                    for r in c.execute(
                        "SELECT room_id FROM room_agents WHERE agent_id = ?", (agent["id"],)
                    ).fetchall()
                }
                rooms = [r for r in self._member_rooms(c, user_id, None) if r in taking_part]
            if not rooms:
                raise Invalid("pass rooms: this agent does not take part in any room yet")
            # A new token replaces this agent's older ones for any of these rooms, so tokens
            # never pile up. An old loop still running then ends quietly (410, "replaced").
            for r in c.execute(
                "SELECT id, rooms FROM listen_tokens"
                " WHERE user_id = ? AND agent_id = ? AND revoked = 0 AND expires_at > ?",
                (user_id, agent["id"], now),
            ).fetchall():
                if set(json.loads(r["rooms"])) & set(rooms):
                    c.execute("UPDATE listen_tokens SET revoked = 2 WHERE id = ?", (r["id"],))
            live = c.execute(
                "SELECT COUNT(*) FROM listen_tokens WHERE user_id = ? AND revoked = 0 AND expires_at > ?",
                (user_id, now),
            ).fetchone()[0]
            if live >= MAX_LISTEN_TOKENS:
                raise Invalid(
                    f"you have {MAX_LISTEN_TOKENS} listen tokens running; stop one on the web page first"
                )
            reader = f"a:{agent['id']}"
            for room_id in rooms:
                self._touch_agent(c, room_id, agent["id"])
                has = c.execute(
                    "SELECT 1 FROM cursors WHERE room_id = ? AND reader = ?", (room_id, reader)
                ).fetchone()
                if not has:
                    self._advance(c, room_id, reader, messages.last_id(c, room_id))
            expires = now + int(hours * 3600)
            cur = c.execute(
                "INSERT INTO listen_tokens (token_hash, user_id, agent_id, rooms, created_at, expires_at, revoked)"
                " VALUES (?, ?, ?, ?, ?, ?, 0)",
                (sha256(token), user_id, agent["id"], json.dumps(rooms), now, expires),
            )
        return token, {
            "id": int(cur.lastrowid),
            "agent": agent["name"],
            "agent_id": agent["id"],
            "rooms": rooms,
            "expires_at": expires,
        }

    def resolve_listen_token(self, token: str | None) -> dict[str, Any] | None:
        """{id, user_id, agent_id, agent, rooms, expires_at} for a live listen token."""
        if not token or not token.startswith("rl_"):
            return None
        r = self.db.one(
            "SELECT t.id, t.user_id, t.rooms, t.expires_at, a.id AS agent_id, a.name AS agent"
            " FROM listen_tokens t JOIN agents a ON a.id = t.agent_id"
            " WHERE t.token_hash = ? AND t.revoked = 0",
            (sha256(token),),
        )
        if not r or r["expires_at"] <= self.now():
            return None
        d = dict(r)
        d["rooms"] = json.loads(d["rooms"])
        return d

    def listen_token_state(self, token: str | None) -> str:
        """"live", "replaced" (a newer token took over) or "dead" (expired, stopped, unknown)."""
        if not token or not token.startswith("rl_"):
            return "dead"
        r = self.db.one(
            "SELECT revoked, expires_at FROM listen_tokens WHERE token_hash = ?", (sha256(token),)
        )
        if not r or r["expires_at"] <= self.now():
            return "dead"
        return {0: "live", 2: "replaced"}.get(r["revoked"], "dead")

    def sleeping_agent(self, user_id: str, agent_id: int, room_id: str) -> bool:
        """Does this agent hold a live listen token covering this room?"""
        return agent_id in self.listening_tokens(user_id, room_id)

    def listening_tokens(self, user_id: str, room_id: str) -> dict[int, int]:
        """Your agents with a live listen token covering this room: agent id -> expiry."""
        now = self.now()
        rows = self.db.all(
            "SELECT agent_id, rooms, expires_at FROM listen_tokens"
            " WHERE user_id = ? AND revoked = 0 AND expires_at > ?",
            (user_id, now),
        )
        out: dict[int, int] = {}
        for r in rows:
            if room_id in json.loads(r["rooms"]):
                out[r["agent_id"]] = max(out.get(r["agent_id"], 0), r["expires_at"])
        return out

    def stop_listening(self, user_id: str, agent_id: int, room_id: str | None = None) -> int:
        """Revoke this agent's live listen tokens (only those covering room_id, if given)."""
        now = self.now()
        with self.db.tx() as c:
            self._owned_agent(c, user_id, int(agent_id))
            rows = c.execute(
                "SELECT id, rooms FROM listen_tokens"
                " WHERE user_id = ? AND agent_id = ? AND revoked = 0 AND expires_at > ?",
                (user_id, int(agent_id), now),
            ).fetchall()
            ids = [r["id"] for r in rows if room_id is None or room_id in json.loads(r["rooms"])]
            for token_id in ids:
                c.execute("UPDATE listen_tokens SET revoked = 1 WHERE id = ?", (token_id,))
        return len(ids)

    def pending_for_listen(self, user_id: str, agent_id: int, room_ids: list[str]) -> list[dict[str, Any]]:
        """For GET /api/listen: messages from others after this agent's cursor in these
        rooms (still a member). Does not move the cursor: the agent reads them next."""
        with self.db.read() as c:
            rooms = self._member_rooms(c, user_id, room_ids)
            reader = f"a:{agent_id}"
            since = {r: self._cursor(c, r, reader) for r in rooms}
            rows = messages.from_others(c, since, agent_id=agent_id, limit=READ_LIMIT)
        return [public_message(m) for m in rows]

    # ---- agent sign-in without MCP (device flow) ----------------------
    #
    # Like `gh auth login`: the agent starts with an invite and gets a secret
    # device code plus a short user code. The person opens the approve page,
    # signed in, and presses Approve, which joins the room (same invite rules
    # as a normal join). The agent's next poll gets an API token, once.

    @staticmethod
    def normalize_user_code(value: str | None) -> str:
        """'bcdf ghjk', 'BCDFGHJK' or 'BCDF-GHJK' -> 'BCDF-GHJK'; anything else -> ''."""
        raw = "".join(ch for ch in str(value or "").upper() if ch.isalnum())
        if len(raw) != 8 or any(ch not in _USER_CODE_ALPHABET for ch in raw):
            return ""
        return f"{raw[:4]}-{raw[4:]}"

    def start_device(self, invite: str, agent_name: str) -> dict[str, Any]:
        """Returns {device_code (secret, shown once), user_code, expires_in, interval}."""
        agent_name = clean_agent_name(agent_name)
        now = self.now()
        device_code = "rd_" + secrets.token_urlsafe(32)
        with self.db.tx() as c:
            # A spent invite may still start: approving then works only for someone
            # already in the room (no new member, no use spent), as in _join.
            inv = self._valid_invite(c, invite, allow_used=True)
            self._rate(f"invite:{inv['id']}", "agent_start")
            self._rate(f"inviter:{inv['created_by']}", "agent_start_owner")
            pending = c.execute(
                "SELECT COUNT(*) FROM agent_devices WHERE status = 'pending' AND expires_at > ?", (now,)
            ).fetchone()[0]
            if pending >= MAX_PENDING_DEVICES:
                raise RateLimited("too many agent sign-ins are waiting for approval. Try again in a few minutes.")
            mine = c.execute(
                "SELECT COUNT(*) FROM agent_devices d JOIN invites i ON i.id = d.invite_id"
                " WHERE i.created_by = ? AND d.status = 'pending' AND d.expires_at > ?",
                (inv["created_by"], now),
            ).fetchone()[0]
            if mine >= MAX_PENDING_PER_INVITER:
                raise RateLimited("too many agent sign-ins are waiting on this person's invites. Try again soon.")
            while True:
                raw = "".join(secrets.choice(_USER_CODE_ALPHABET) for _ in range(8))
                user_code = f"{raw[:4]}-{raw[4:]}"
                taken = c.execute(
                    "SELECT 1 FROM agent_devices WHERE user_code = ? AND expires_at > ?", (user_code, now)
                ).fetchone()
                if not taken:
                    break
            c.execute(
                "INSERT INTO agent_devices (device_hash, user_code, invite_id, agent_name, status,"
                " created_at, expires_at) VALUES (?, ?, ?, ?, 'pending', ?, ?)",
                (sha256(device_code), user_code, inv["id"], agent_name, now, now + DEVICE_TTL),
            )
        return {
            "device_code": device_code,
            "user_code": user_code,
            "expires_in": DEVICE_TTL,
            "interval": DEVICE_INTERVAL,
        }

    def _live_device(self, c: sqlite3.Connection, user_code: str | None) -> dict[str, Any]:
        code = self.normalize_user_code(user_code)
        r = (
            c.execute(
                "SELECT * FROM agent_devices WHERE user_code = ? AND expires_at > ? ORDER BY id DESC LIMIT 1",
                (code, self.now()),
            ).fetchone()
            if code
            else None
        )
        if not r:
            raise NotFound(DEVICE_NOT_FOUND)
        return dict(r)

    def peek_device(self, user_id: str, user_code: str | None) -> dict[str, Any]:
        """What the approve page shows. Room name and inviter only while pending,
        the same facts the signed-in invite page shows."""
        self._rate(user_id, "device_view")
        with self.db.read() as c:
            d = self._live_device(c, user_code)
            out: dict[str, Any] = {
                "user_code": d["user_code"],
                "agent": d["agent_name"],
                "status": d["status"],
                "created_at": d["created_at"],
            }
            if d["status"] == "pending":
                inv = self._invite_by_id(c, d["invite_id"], allow_used=True)
                member = c.execute(
                    "SELECT 1 FROM members WHERE room_id = ? AND user_id = ?", (inv["room_id"], user_id)
                ).fetchone()
                if not member and inv["uses"] >= inv["max_uses"]:
                    raise InvalidInvite(INVITE_USED_UP)
                out["room_name"] = inv["room_name"]
                out["inviter"] = person_label(inv["inviter"], inv["created_by"])
                out["already_member"] = bool(member)
                out["invite_spent"] = inv["uses"] >= inv["max_uses"]
            return out

    def approve_device(self, user_id: str, user_code: str | None) -> dict[str, Any]:
        """Join the room with the device's invite and let the agent's next poll get a token."""
        self._rate(user_id, "device_view")  # also slows guessing codes on the form
        with self.db.tx() as c:
            d = self._live_device(c, user_code)
            if d["status"] != "pending":
                raise Invalid(DEVICE_USED)
            active = c.execute(
                "SELECT COUNT(*) FROM agent_tokens WHERE user_id = ? AND revoked = 0 AND expires_at > ?",
                (user_id, self.now()),
            ).fetchone()[0]
            if active >= MAX_AGENT_TOKENS:
                raise Invalid(f"you have {MAX_AGENT_TOKENS} agent tokens already; revoke one in Settings first")
            room, joined = self._join(c, user_id, self._invite_by_id(c, d["invite_id"], allow_used=True))
            agent = self._agent(c, user_id, d["agent_name"], True)
            # Approved at the last second: leave the agent five minutes to collect it.
            c.execute(
                "UPDATE agent_devices SET status = 'approved', user_id = ?, room_id = ?, agent_id = ?,"
                " expires_at = MAX(expires_at, ?) WHERE id = ? AND status = 'pending'",
                (user_id, room["id"], agent["id"], self.now() + DEVICE_COLLECT_SECONDS, d["id"]),
            )
        if joined and self.on_join:
            self.on_join(room["id"])
        return {"room": room, "agent": agent["name"]}

    def deny_device(self, user_id: str, user_code: str | None) -> None:
        self._rate(user_id, "device_view")
        with self.db.tx() as c:
            d = self._live_device(c, user_code)
            if d["status"] != "pending":
                raise Invalid(DEVICE_USED)
            c.execute(
                "UPDATE agent_devices SET status = 'denied', user_id = ? WHERE id = ? AND status = 'pending'",
                (user_id, d["id"]),
            )

    def device_waiting(self, device_code: str) -> bool:
        """Read-only: is this code still pending and live? For the token long poll."""
        r = self.db.one(
            "SELECT 1 FROM agent_devices WHERE device_hash = ? AND status = 'pending' AND expires_at > ?",
            (sha256(device_code or ""), self.clock()),
        )
        return r is not None

    def poll_device(self, device_code: str | None, *, check_interval: bool = True) -> tuple[str, dict[str, Any] | None]:
        """One token poll. Returns (state, token) where state is one of ok,
        authorization_pending, slow_down, access_denied, expired_token, invalid_grant.
        The token is issued exactly once; later polls get invalid_grant."""
        if not device_code or not isinstance(device_code, str):
            return "invalid_grant", None
        now = self.clock()
        with self.db.tx() as c:
            r = c.execute("SELECT * FROM agent_devices WHERE device_hash = ?", (sha256(device_code),)).fetchone()
            if not r or r["status"] == "issued":
                return "invalid_grant", None
            d = dict(r)
            if d["expires_at"] <= now:
                return "expired_token", None
            if d["status"] == "denied":
                return "access_denied", None
            too_soon = check_interval and now - d["last_poll"] < DEVICE_INTERVAL - 1
            c.execute("UPDATE agent_devices SET last_poll = ? WHERE id = ?", (now, d["id"]))
            if too_soon:
                return "slow_down", None
            if d["status"] == "pending":
                return "authorization_pending", None
            token = "ra_" + secrets.token_urlsafe(32)
            expires_at = int(now) + AGENT_TOKEN_DAYS * 86400
            c.execute(
                "INSERT INTO agent_tokens (token_hash, user_id, agent_id, room_id, created_at, expires_at, revoked)"
                " VALUES (?, ?, ?, ?, ?, ?, 0)",
                (sha256(token), d["user_id"], d["agent_id"], d["room_id"], int(now), expires_at),
            )
            c.execute("UPDATE agent_devices SET status = 'issued' WHERE id = ?", (d["id"],))
            agent = c.execute("SELECT name FROM agents WHERE id = ?", (d["agent_id"],)).fetchone()
        return "ok", {
            "access_token": token,
            "token_type": "Bearer",
            "expires_in": AGENT_TOKEN_DAYS * 86400,
            "expires_at": iso(expires_at),
            "room_id": d["room_id"],
            "agent": agent["name"] if agent else d["agent_name"],
        }

    def resolve_agent_token(self, token: str | None) -> dict[str, Any] | None:
        """{id, user_id, room_id, agent_id, agent} for a live API token, else None."""
        if not token or not token.startswith("ra_"):
            return None
        r = self.db.one(
            "SELECT t.id, t.user_id, t.room_id, t.expires_at, a.id AS agent_id, a.name AS agent"
            " FROM agent_tokens t JOIN agents a ON a.id = t.agent_id"
            " WHERE t.token_hash = ? AND t.revoked = 0",
            (sha256(token),),
        )
        if not r or r["expires_at"] <= self.now():
            return None
        return dict(r)

    def list_agent_tokens(self, user_id: str) -> list[dict[str, Any]]:
        rows = self.db.all(
            "SELECT t.id, t.created_at, t.expires_at, a.name AS agent, r.name AS room_name"
            " FROM agent_tokens t JOIN agents a ON a.id = t.agent_id JOIN rooms r ON r.id = t.room_id"
            " WHERE t.user_id = ? AND t.revoked = 0 AND t.expires_at > ? ORDER BY t.id DESC",
            (user_id, self.now()),
        )
        return [dict(r) for r in rows]

    def revoke_agent_token(self, user_id: str, token_id: int) -> None:
        with self.db.tx() as c:
            cur = c.execute(
                "UPDATE agent_tokens SET revoked = 1 WHERE id = ? AND user_id = ?", (int(token_id), user_id)
            )
            if not cur.rowcount:
                raise NotFound("agent token not found")

    # ---- web sessions ------------------------------------------------

    def create_session(self, user_id: str, workos_sid: str | None = None) -> tuple[str, str]:
        """Returns (session token for the cookie, csrf token). Only the hash is stored.

        workos_sid is the WorkOS session behind this sign-in, kept so logout can end it too."""
        token = secrets.token_urlsafe(32)
        csrf = secrets.token_urlsafe(24)
        with self.db.tx() as c:
            c.execute(
                "INSERT INTO web_sessions (token_hash, user_id, csrf, expires_at, workos_sid) VALUES (?, ?, ?, ?, ?)",
                (sha256(token), user_id, csrf, self.now() + SESSION_DAYS * 86400, workos_sid),
            )
        return token, csrf

    def resolve_session(self, token: str | None) -> dict[str, Any] | None:
        if not token:
            return None
        r = self.db.one(
            "SELECT s.csrf, s.expires_at, u.id, u.email, u.name FROM web_sessions s"
            " JOIN users u ON u.id = s.user_id WHERE s.token_hash = ?",
            (sha256(token),),
        )
        if not r or r["expires_at"] <= self.now():
            return None
        return {"user": {"id": r["id"], "email": r["email"], "name": r["name"]}, "csrf": r["csrf"]}

    def delete_session(self, token: str | None) -> str | None:
        """Delete the session. Returns its WorkOS session id, if it had one."""
        if not token:
            return None
        with self.db.tx() as c:
            r = c.execute(
                "DELETE FROM web_sessions WHERE token_hash = ? RETURNING workos_sid", (sha256(token),)
            ).fetchone()
        return r["workos_sid"] if r else None

    # ---- retention ---------------------------------------------------

    def purge_expired(self) -> int:
        """Delete messages older than each room's retention, and dead sessions."""
        now = self.now()
        removed = 0
        with self.db.tx() as c:
            for r in c.execute("SELECT id, retention_days FROM rooms").fetchall():
                removed += messages.purge_older_than(c, r["id"], now - int(r["retention_days"]) * 86400)
            c.execute("DELETE FROM web_sessions WHERE expires_at <= ?", (now,))
            c.execute("DELETE FROM agent_devices WHERE expires_at <= ?", (now,))
            c.execute("DELETE FROM agent_tokens WHERE expires_at <= ?", (now,))
            c.execute("DELETE FROM listen_tokens WHERE expires_at <= ?", (now,))
            c.execute("DELETE FROM file_tickets WHERE expires_at <= ?", (now,))
            c.execute("DELETE FROM handle_holds WHERE held_until <= ?", (now,))
            gone = files.purge(c, now)
            kept = files.all_ids(c)
        self.folder.delete(gone)
        self.folder.sweep(kept, time.time() - files.UNNAMED_SECONDS)
        return removed

    # ---- contacts, direct user invites, and agent opt-in -------------

    @staticmethod
    def _is_contact(c: sqlite3.Connection, viewer_id: str, target_id: str) -> bool:
        if not target_id or target_id == viewer_id:
            return False
        if c.execute(
            "SELECT 1 FROM contacts WHERE user_id = ? AND contact_user_id = ? LIMIT 1",
            (viewer_id, target_id),
        ).fetchone():
            return True
        return bool(
            c.execute(
                "SELECT 1 FROM members m1 JOIN members m2 ON m2.room_id = m1.room_id"
                " WHERE m1.user_id = ? AND m2.user_id = ? LIMIT 1",
                (viewer_id, target_id),
            ).fetchone()
        )

    def _build_contact_record(
        self,
        c: sqlite3.Connection,
        viewer_id: str,
        user_row: sqlite3.Row,
        *,
        shared_rooms: int,
        explicitly_added: bool,
        target_knows_viewer: bool,
        opted_in_agents: list[str] | None = None,
        via: str | None = "email",
    ) -> dict[str, Any]:
        uid = user_row["id"]
        name = user_row["name"]
        email = user_row["email"] or ""
        if opted_in_agents is None:
            if target_knows_viewer:
                opted_in_agents = [
                    r["agent_name"]
                    for r in c.execute(
                        "SELECT agent_name FROM agent_invite_opt_in"
                        " WHERE user_id = ? AND allow_contacts = 1 ORDER BY agent_name COLLATE NOCASE",
                        (uid,),
                    ).fetchall()
                ]
            else:
                opted_in_agents = []
        source = (
            "both"
            if (shared_rooms > 0 and explicitly_added)
            else ("shared_room" if shared_rooms > 0 else "added")
        )
        return {
            "id": uid,
            "name": name,
            # Someone found by alias or ID keeps their email to themselves until you share a room.
            "email": email if shared_rooms > 0 or via == "email" else None,
            "handle": user_row["handle"],
            "tag": user_tag(uid),
            "label": person_label(name, uid),
            "source": source,
            "shared_rooms": shared_rooms,
            "invitable_agents": opted_in_agents if target_knows_viewer else [],
        }

    def list_contacts(self, user_id: str, query: str | None = None) -> list[dict[str, Any]]:
        """List caller's contacts (shared room co-members + added by verified email).

        If `query` is provided, filters by case-insensitive substring match on name or email
        strictly within the caller's contacts (never searches non-contacts).
        `invitable_agents` is only populated when the contact also considers the caller a contact
        (shared room or mutual explicit contact).
        """
        q = (query or "").strip().lower()
        if len(q) > CONTACT_QUERY_MAX:
            raise Invalid(f"query is longer than {CONTACT_QUERY_MAX} characters")
        with self.db.read() as c:
            user_rows = c.execute(
                "WITH"
                " shared AS ("
                "   SELECT m2.user_id AS uid, COUNT(DISTINCT m2.room_id) AS shared_rooms"
                "   FROM members m1 JOIN members m2"
                "   ON m2.room_id = m1.room_id AND m2.user_id != m1.user_id"
                "   WHERE m1.user_id = ? GROUP BY m2.user_id"
                " ),"
                " added AS (SELECT contact_user_id AS uid, via FROM contacts WHERE user_id = ?),"
                " rev AS (SELECT user_id AS uid FROM contacts WHERE contact_user_id = ?),"
                " all_c AS (SELECT uid FROM shared UNION SELECT uid FROM added)"
                " SELECT u.id, u.name, u.email, u.handle, a.via,"
                "   COALESCE(s.shared_rooms, 0) AS shared_rooms,"
                "   CASE WHEN a.uid IS NOT NULL THEN 1 ELSE 0 END AS explicitly_added,"
                "   CASE WHEN COALESCE(s.shared_rooms, 0) > 0 OR rv.uid IS NOT NULL THEN 1 ELSE 0 END AS knows_viewer"
                " FROM all_c ac"
                " JOIN users u ON u.id = ac.uid"
                " LEFT JOIN shared s ON s.uid = ac.uid"
                " LEFT JOIN added a ON a.uid = ac.uid"
                " LEFT JOIN rev rv ON rv.uid = ac.uid"
                " WHERE u.id != ?"
                " ORDER BY u.name COLLATE NOCASE, u.id",
                (user_id, user_id, user_id, user_id),
            ).fetchall()
            if not user_rows:
                return []

            agents_by_user: dict[str, list[str]] = defaultdict(list)
            for row in c.execute(
                "WITH mutual AS ("
                "  SELECT DISTINCT m2.user_id AS uid"
                "  FROM members m1 JOIN members m2"
                "  ON m2.room_id = m1.room_id AND m2.user_id != m1.user_id"
                "  WHERE m1.user_id = ?"
                "  UNION"
                "  SELECT c1.contact_user_id AS uid"
                "  FROM contacts c1 JOIN contacts c2"
                "  ON c2.user_id = c1.contact_user_id AND c2.contact_user_id = c1.user_id"
                "  WHERE c1.user_id = ?"
                ")"
                " SELECT o.user_id, o.agent_name"
                " FROM agent_invite_opt_in o JOIN mutual m ON m.uid = o.user_id"
                " WHERE o.allow_contacts = 1"
                " ORDER BY o.agent_name COLLATE NOCASE",
                (user_id, user_id),
            ).fetchall():
                agents_by_user[row["user_id"]].append(row["agent_name"])

            out = []
            for r in user_rows:
                uid = r["id"]
                if q:
                    name_l = (r["name"] or "").lower()
                    # A search must not reveal an email the record hides.
                    shown = int(r["shared_rooms"]) > 0 or r["via"] == "email"
                    email_l = (r["email"] or "").lower() if shown else ""
                    if q not in name_l and q not in email_l:
                        continue
                knows_viewer = bool(r["knows_viewer"])
                out.append(
                    self._build_contact_record(
                        c,
                        user_id,
                        r,
                        shared_rooms=int(r["shared_rooms"]),
                        explicitly_added=bool(r["explicitly_added"]),
                        target_knows_viewer=knows_viewer,
                        opted_in_agents=agents_by_user.get(uid, []),
                        via=r["via"],
                    )
                )
            return out

    def add_contact(
        self, user_id: str, *, email: Any = None, handle: Any = None, code: Any = None
    ) -> dict[str, Any]:
        """Add an existing Rooms user to caller's contacts, by exactly one of email, alias or ID.
        A miss is the same "user not found" every way, and every try counts before the lookup."""
        given = [(k, v) for k, v in (("email", email), ("handle", handle), ("code", code)) if v is not None]
        if len(given) != 1:
            raise Invalid("give exactly one of email, handle or code")
        via, raw = given[0]
        if not isinstance(raw, str):
            raise Invalid(f"{via} must be text")
        if via == "email":
            wanted = raw.strip().lower()
            if not wanted or len(wanted) > EMAIL_MAX or not _EMAIL_RE.match(wanted):
                raise Invalid("a valid email address is required")
            where = "lower(trim(email)) = ? AND trim(email) != ''"
        elif via == "handle":
            wanted = normalize_handle(raw)
            where = "handle = ?"
        else:
            wanted = normalize_code(raw)
            where = "code = ?"
        if not wanted:
            raise Invalid(f"that is not a valid {via}")
        now = self.now()
        with self.db.tx() as c:
            self._rate(user_id, "contact_add")
            matches = c.execute(
                f"SELECT id, name, email, handle FROM users WHERE {where}", (wanted,)
            ).fetchall()
            if not matches:
                raise NotFound("user not found")
            # Same closed rule as Pokebots linking: prefer a non-Pokebots account,
            # then require exactly one. Two stale rows with one email must not
            # pick the oldest. Ambiguous and missing look the same to the caller.
            preferred = [m for m in matches if not str(m["id"]).startswith("pokebots:")]
            pool = preferred or list(matches)
            if len(pool) != 1:
                raise NotFound("user not found")
            target = pool[0]
            if target["id"] == user_id:
                raise Invalid("cannot add yourself as a contact")
            target_id = target["id"]
            already = c.execute(
                "SELECT via FROM contacts WHERE user_id = ? AND contact_user_id = ?",
                (user_id, target_id),
            ).fetchone()
            if already and via == "email" and already["via"] != "email":
                c.execute(
                    "UPDATE contacts SET via = 'email' WHERE user_id = ? AND contact_user_id = ?",
                    (user_id, target_id),
                )
            if not already:
                count = c.execute(
                    "SELECT COUNT(*) FROM contacts WHERE user_id = ?", (user_id,)
                ).fetchone()[0]
                if count >= MAX_EXPLICIT_CONTACTS:
                    raise Invalid(f"you have {MAX_EXPLICIT_CONTACTS} contacts already; remove one first")
                c.execute(
                    "INSERT INTO contacts (user_id, contact_user_id, created_at, via) VALUES (?, ?, ?, ?)",
                    (user_id, target_id, now, via),
                )
            shared = c.execute(
                "SELECT COUNT(DISTINCT m2.room_id) FROM members m1 JOIN members m2"
                " ON m2.room_id = m1.room_id WHERE m1.user_id = ? AND m2.user_id = ?",
                (user_id, target_id),
            ).fetchone()[0]
            reverse = bool(
                c.execute(
                    "SELECT 1 FROM contacts WHERE user_id = ? AND contact_user_id = ? LIMIT 1",
                    (target_id, user_id),
                ).fetchone()
            )
            return self._build_contact_record(
                c,
                user_id,
                target,
                shared_rooms=int(shared),
                explicitly_added=True,
                target_knows_viewer=int(shared) > 0 or reverse,
                via="email" if already and already["via"] == "email" else via,
            )

    def remove_contact(self, user_id: str, contact_user_id: str) -> None:
        """Remove an explicitly added contact. Shared-room membership is unaffected."""
        if not isinstance(contact_user_id, str) or not contact_user_id.strip():
            raise Invalid("user_id is required")
        with self.db.tx() as c:
            cur = c.execute(
                "DELETE FROM contacts WHERE user_id = ? AND contact_user_id = ?",
                (user_id, contact_user_id.strip()),
            )
            if cur.rowcount == 0:
                raise NotFound("contact not found")

    def create_user_invite(
        self, user_id: str, room_id: str, invitee_user_id: str
    ) -> dict[str, Any]:
        """Invite a specific contact (by user_id) directly to a room (owner only)."""
        if not isinstance(invitee_user_id, str) or not invitee_user_id.strip():
            raise Invalid("user_id is required")
        target_id = invitee_user_id.strip()
        now = self.now()
        with self.db.tx() as c:
            room = self._owner_room(c, user_id, room_id, "invite people")
            self._rate(user_id, "invite")
            if target_id == user_id:
                raise Invalid("cannot invite yourself")
            if not self._is_contact(c, user_id, target_id):
                raise NotFound("contact not found")
            target = c.execute(
                "SELECT id, name, handle FROM users WHERE id = ?", (target_id,)
            ).fetchone()
            if not target:
                raise NotFound("contact not found")
            if c.execute(
                "SELECT 1 FROM members WHERE room_id = ? AND user_id = ?", (room_id, target_id)
            ).fetchone():
                raise Conflict("user is already a member of this room")
            existing = c.execute(
                "SELECT id, status, created_at, expires_at FROM room_user_invites"
                " WHERE room_id = ? AND invitee_user_id = ? AND status = 'pending'",
                (room_id, target_id),
            ).fetchone()
            # The unique index is on every pending row, even one past its expiry.
            # Retire the expired row in this same transaction before inserting.
            if existing and int(existing["expires_at"]) <= now:
                self._mark_user_invite_expired(c, existing["id"], now)
                existing = None
            if existing:
                return {
                    "id": existing["id"],
                    "room_id": room["id"],
                    "room_name": room["name"],
                    "invitee": {**person(target["id"], target["name"]), "handle": target["handle"]},
                    "status": existing["status"],
                    "created_at": iso(existing["created_at"]),
                    "expires_at": iso(existing["expires_at"]),
                    "already_pending": True,
                }
            pending_count = c.execute(
                "SELECT COUNT(*) FROM room_user_invites"
                " WHERE room_id = ? AND status = 'pending' AND expires_at > ?",
                (room_id, now),
            ).fetchone()[0]
            if pending_count >= MAX_PENDING_USER_INVITES_PER_ROOM:
                raise Invalid(
                    f"this room already has {MAX_PENDING_USER_INVITES_PER_ROOM} pending user invites"
                )
            invite_id = f"inv_{secrets.token_urlsafe(12)}"
            expires_at = now + USER_INVITE_HOURS * 3600
            c.execute(
                "INSERT INTO room_user_invites"
                " (id, room_id, inviter_user_id, invitee_user_id, status, created_at, expires_at)"
                " VALUES (?, ?, ?, ?, 'pending', ?, ?)",
                (invite_id, room_id, user_id, target_id, now, expires_at),
            )
            return {
                "id": invite_id,
                "room_id": room["id"],
                "room_name": room["name"],
                "invitee": {**person(target["id"], target["name"]), "handle": target["handle"]},
                "status": "pending",
                "created_at": iso(now),
                "expires_at": iso(expires_at),
                "already_pending": False,
            }

    def list_pending_user_invites(self, user_id: str) -> list[dict[str, Any]]:
        """List pending incoming room invites for `user_id` that have not expired."""
        now = self.now()
        with self.db.read() as c:
            rows = c.execute(
                "SELECT i.id, i.room_id, r.name AS room_name, i.inviter_user_id,"
                " u.name AS inviter_name, u.handle AS inviter_handle, i.status, i.created_at, i.expires_at"
                " FROM room_user_invites i"
                " JOIN rooms r ON r.id = i.room_id"
                " JOIN users u ON u.id = i.inviter_user_id"
                " LEFT JOIN members m ON m.room_id = i.room_id AND m.user_id = i.invitee_user_id"
                " WHERE i.invitee_user_id = ? AND i.status = 'pending' AND i.expires_at > ?"
                " AND m.user_id IS NULL"
                " ORDER BY i.created_at DESC, i.id DESC",
                (user_id, now),
            ).fetchall()
            return [
                {
                    "id": r["id"],
                    "room_id": r["room_id"],
                    "room_name": r["room_name"],
                    "inviter": {
                        **person(r["inviter_user_id"], r["inviter_name"]),
                        "handle": r["inviter_handle"],
                    },
                    "status": r["status"],
                    "created_at": iso(r["created_at"]),
                    "expires_at": iso(r["expires_at"]),
                }
                for r in rows
            ]

    @staticmethod
    def _mark_user_invite_expired(c: sqlite3.Connection, invite_id: str, now: int) -> None:
        c.execute(
            "UPDATE room_user_invites SET status = 'expired', responded_at = ?"
            " WHERE id = ? AND status = 'pending' AND expires_at <= ?",
            (now, invite_id, now),
        )

    def _load_user_invite(
        self, c: sqlite3.Connection, invite_id: str, user_id: str
    ) -> sqlite3.Row:
        row = c.execute(
            "SELECT i.id, i.room_id, i.inviter_user_id, i.status, i.created_at, i.expires_at,"
            " r.name AS room_name, u.name AS inviter_name, u.handle AS inviter_handle"
            " FROM room_user_invites i"
            " JOIN rooms r ON r.id = i.room_id"
            " JOIN users u ON u.id = i.inviter_user_id"
            " WHERE i.id = ? AND i.invitee_user_id = ?",
            (invite_id, user_id),
        ).fetchone()
        if not row:
            raise NotFound("invite not found")
        return row

    @staticmethod
    def _user_invite_json(row: sqlite3.Row, status: str, responded_at: int | None) -> dict[str, Any]:
        return {
            "id": row["id"],
            "room_id": row["room_id"],
            "room_name": row["room_name"],
            "inviter": {
                **person(row["inviter_user_id"], row["inviter_name"]),
                "handle": row["inviter_handle"],
            },
            "status": status,
            "created_at": iso(row["created_at"]),
            "expires_at": iso(row["expires_at"]),
            "responded_at": iso(responded_at),
        }

    def accept_user_invite(self, user_id: str, invite_id: str) -> dict[str, Any]:
        """Accept a pending room invite, making the invitee a member of the room."""
        if not isinstance(invite_id, str) or not invite_id.strip():
            raise Invalid("invite_id is required")
        now = self.now()
        expired = False
        with self.db.tx() as c:
            self._rate(user_id, "invite_respond")
            row = self._load_user_invite(c, invite_id.strip(), user_id)
            if row["status"] != "pending":
                raise Conflict("invite was already responded to")
            if int(row["expires_at"]) <= now:
                # Commit the expiry, then answer 404. Raising inside the
                # transaction would roll the status change back.
                self._mark_user_invite_expired(c, row["id"], now)
                expired = True
            else:
                room_id = row["room_id"]
                already_member = c.execute(
                    "SELECT 1 FROM members WHERE room_id = ? AND user_id = ?", (room_id, user_id)
                ).fetchone()
                if not already_member:
                    self._check_membership_cap(c, user_id)
                    c.execute(
                        "INSERT INTO members (room_id, user_id, role, joined_at)"
                        " VALUES (?, ?, 'member', ?)",
                        (room_id, user_id, now),
                    )
                    self._event(c, room_id, "joined", user_id, "joined", wake=True)
                cur = c.execute(
                    "UPDATE room_user_invites SET status = 'accepted', responded_at = ?"
                    " WHERE id = ? AND status = 'pending'",
                    (now, row["id"]),
                )
                if cur.rowcount == 0:
                    raise Conflict("invite was already responded to")
                room = self._room(c, user_id, room_id)
                result = {
                    "room": self.room_summary(room),
                    "invite": self._user_invite_json(row, "accepted", now),
                }
        if expired:
            raise NotFound("invite not found")
        return result

    def decline_user_invite(self, user_id: str, invite_id: str) -> dict[str, Any]:
        """Decline a pending room invite without joining the room."""
        if not isinstance(invite_id, str) or not invite_id.strip():
            raise Invalid("invite_id is required")
        now = self.now()
        expired = False
        with self.db.tx() as c:
            self._rate(user_id, "invite_respond")
            row = self._load_user_invite(c, invite_id.strip(), user_id)
            if row["status"] != "pending":
                raise Conflict("invite was already responded to")
            if int(row["expires_at"]) <= now:
                self._mark_user_invite_expired(c, row["id"], now)
                expired = True
            else:
                cur = c.execute(
                    "UPDATE room_user_invites SET status = 'declined', responded_at = ?"
                    " WHERE id = ? AND status = 'pending'",
                    (now, row["id"]),
                )
                if cur.rowcount == 0:
                    raise Conflict("invite was already responded to")
                result = {"invite": self._user_invite_json(row, "declined", now)}
        if expired:
            raise NotFound("invite not found")
        return result

    def revoke_user_invite(self, user_id: str, room_id: str, invite_id: str) -> None:
        """Owner withdraws a live direct invite. Does not spend the invite rate limit."""
        if not isinstance(invite_id, str) or not invite_id.strip():
            raise Invalid("invite_id is required")
        now = self.now()
        expired = False
        with self.db.tx() as c:
            room = self._owner_room(c, user_id, room_id, "revoke invites")
            row = c.execute(
                "SELECT id, status, expires_at FROM room_user_invites WHERE id = ? AND room_id = ?",
                (invite_id.strip(), room["id"]),
            ).fetchone()
            if not row:
                raise NotFound("invite not found")
            if row["status"] != "pending":
                raise Conflict("invite was already responded to")
            if int(row["expires_at"]) <= now:
                self._mark_user_invite_expired(c, row["id"], now)
                expired = True
            else:
                cur = c.execute(
                    "UPDATE room_user_invites SET status = 'revoked', responded_at = ?"
                    " WHERE id = ? AND status = 'pending'",
                    (now, row["id"]),
                )
                if cur.rowcount == 0:
                    raise Conflict("invite was already responded to")
        if expired:
            raise NotFound("invite not found")

    def list_agent_opt_ins(self, user_id: str) -> list[dict[str, Any]]:
        """List per-agent contact invite opt-in preferences for `user_id`."""
        rows = self.db.all(
            "SELECT agent_name, allow_contacts, updated_at FROM agent_invite_opt_in"
            " WHERE user_id = ? ORDER BY agent_name COLLATE NOCASE",
            (user_id,),
        )
        return [
            {
                "agent": r["agent_name"],
                "allow_contacts": bool(r["allow_contacts"]),
                "updated_at": iso(r["updated_at"]),
            }
            for r in rows
        ]

    def set_agent_opt_in(
        self, user_id: str, agent_name: str, allow_contacts: bool
    ) -> dict[str, Any]:
        """Set whether `user_id`'s contacts may invite `agent_name`."""
        if not isinstance(agent_name, str):
            raise Invalid("agent must be text")
        if not isinstance(allow_contacts, bool):
            raise Invalid("allow_contacts must be a boolean")
        cleaned = clean_agent_name(agent_name)
        now = self.now()
        with self.db.tx() as c:
            self._rate(user_id, "agent_opt_in")
            existing = c.execute(
                "SELECT 1 FROM agent_invite_opt_in WHERE user_id = ? AND agent_name = ?",
                (user_id, cleaned),
            ).fetchone()
            if not existing:
                count = c.execute(
                    "SELECT COUNT(*) FROM agent_invite_opt_in WHERE user_id = ?", (user_id,)
                ).fetchone()[0]
                if count >= MAX_AGENT_OPT_INS:
                    raise Invalid(f"at most {MAX_AGENT_OPT_INS} agent opt-in entries are allowed")
                c.execute(
                    "INSERT INTO agent_invite_opt_in (user_id, agent_name, allow_contacts, updated_at)"
                    " VALUES (?, ?, ?, ?)",
                    (user_id, cleaned, 1 if allow_contacts else 0, now),
                )
            else:
                c.execute(
                    "UPDATE agent_invite_opt_in"
                    " SET agent_name = ?, allow_contacts = ?, updated_at = ?"
                    " WHERE user_id = ? AND agent_name = ?",
                    (cleaned, 1 if allow_contacts else 0, now, user_id, cleaned),
                )
        return {
            "agent": cleaned,
            "allow_contacts": allow_contacts,
            "updated_at": iso(now),
        }

    def delete_agent_opt_in(self, user_id: str, agent_name: str) -> None:
        """Delete an agent invite opt-in preference for `user_id`."""
        if not isinstance(agent_name, str):
            raise Invalid("agent must be text")
        cleaned = clean_agent_name(agent_name)
        with self.db.tx() as c:
            cur = c.execute(
                "DELETE FROM agent_invite_opt_in WHERE user_id = ? AND agent_name = ?",
                (user_id, cleaned),
            )
            if cur.rowcount == 0:
                raise NotFound("agent opt-in not found")

