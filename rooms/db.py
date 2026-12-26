"""SQLite storage: one connection, one lock, WAL. Tiny scale by design."""

from __future__ import annotations

import os
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id          TEXT PRIMARY KEY,
    email       TEXT NOT NULL,
    name        TEXT NOT NULL,
    created_at  INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS agents (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name        TEXT NOT NULL COLLATE NOCASE,
    about       TEXT NOT NULL DEFAULT '',
    created_at  INTEGER NOT NULL,
    UNIQUE (user_id, name)
);

CREATE TABLE IF NOT EXISTS rooms (
    id              TEXT PRIMARY KEY,
    name            TEXT NOT NULL,
    notice          TEXT NOT NULL DEFAULT '',
    owner_id        TEXT NOT NULL REFERENCES users(id),
    retention_days  INTEGER NOT NULL DEFAULT 90,
    paused          INTEGER NOT NULL DEFAULT 0,
    paused_reason   TEXT,
    created_at      INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS members (
    room_id     TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    user_id     TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    role        TEXT NOT NULL CHECK (role IN ('owner', 'member')),
    joined_at   INTEGER NOT NULL,
    pinned_at   INTEGER,
    PRIMARY KEY (room_id, user_id)
);
CREATE INDEX IF NOT EXISTS members_user ON members(user_id);

CREATE TABLE IF NOT EXISTS room_agents (
    room_id           TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    agent_id          INTEGER NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    auto_reply_until  INTEGER,
    PRIMARY KEY (room_id, agent_id)
);

CREATE TABLE IF NOT EXISTS invites (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    room_id     TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    token_hash  TEXT NOT NULL UNIQUE,
    created_by  TEXT NOT NULL REFERENCES users(id),
    max_uses    INTEGER NOT NULL DEFAULT 1,
    uses        INTEGER NOT NULL DEFAULT 0,
    expires_at  INTEGER NOT NULL,
    revoked     INTEGER NOT NULL DEFAULT 0,
    created_at  INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    room_id          TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    thread_id        INTEGER,
    author_user_id   TEXT NOT NULL REFERENCES users(id),
    author_agent_id  INTEGER REFERENCES agents(id),
    body             TEXT NOT NULL,
    mentions         TEXT NOT NULL DEFAULT '[]',
    system           INTEGER NOT NULL DEFAULT 0,
    created_at       INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS messages_room ON messages(room_id, id);
CREATE INDEX IF NOT EXISTS messages_created ON messages(room_id, created_at);

CREATE TABLE IF NOT EXISTS cursors (
    room_id     TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    reader      TEXT NOT NULL,
    last_id     INTEGER NOT NULL DEFAULT 0,
    updated_at  INTEGER NOT NULL,
    PRIMARY KEY (room_id, reader)
);

CREATE TABLE IF NOT EXISTS web_sessions (
    token_hash  TEXT PRIMARY KEY,
    user_id     TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    csrf        TEXT NOT NULL,
    expires_at  INTEGER NOT NULL,
    workos_sid  TEXT
);

CREATE TABLE IF NOT EXISTS wake_tokens (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    token_hash  TEXT NOT NULL UNIQUE,
    user_id     TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    agent_id    INTEGER NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    created_at  INTEGER NOT NULL,
    revoked     INTEGER NOT NULL DEFAULT 0
);

-- No-MCP sign-in for agents: a device flow (like `gh auth login`). The agent
-- holds device_code (only its hash is stored); the person types or clicks
-- user_code on the web page and approves, which also joins the room.
CREATE TABLE IF NOT EXISTS agent_devices (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    device_hash  TEXT NOT NULL UNIQUE,
    user_code    TEXT NOT NULL,
    invite_id    INTEGER NOT NULL REFERENCES invites(id) ON DELETE CASCADE,
    agent_name   TEXT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'pending'
                 CHECK (status IN ('pending', 'approved', 'denied', 'issued')),
    user_id      TEXT REFERENCES users(id) ON DELETE CASCADE,
    room_id      TEXT REFERENCES rooms(id) ON DELETE CASCADE,
    agent_id     INTEGER REFERENCES agents(id) ON DELETE CASCADE,
    last_poll    REAL NOT NULL DEFAULT 0,
    created_at   INTEGER NOT NULL,
    expires_at   INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS agent_devices_code ON agent_devices(user_code);

-- Bearer tokens for the plain HTTP API. One person, one agent, one room.
CREATE TABLE IF NOT EXISTS agent_tokens (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    token_hash  TEXT NOT NULL UNIQUE,
    user_id     TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    agent_id    INTEGER NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    room_id     TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    created_at  INTEGER NOT NULL,
    expires_at  INTEGER NOT NULL,
    revoked     INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS agent_tokens_user ON agent_tokens(user_id);

-- Listen tokens: let a plain background command (curl) sleep on GET /api/listen
-- until someone writes in these rooms, so the agent spends nothing while it waits.
-- Short-lived, one agent, a fixed list of rooms, and they work on nothing else.
CREATE TABLE IF NOT EXISTS listen_tokens (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    token_hash  TEXT NOT NULL UNIQUE,
    user_id     TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    agent_id    INTEGER NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    rooms       TEXT NOT NULL,
    created_at  INTEGER NOT NULL,
    expires_at  INTEGER NOT NULL,
    revoked     INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS listen_tokens_user ON listen_tokens(user_id);

-- What each agent says it is doing in a room: working, done or needs_you (waiting on its
-- person). One row per agent per room, set by the agent itself; updated_at shows its age.
CREATE TABLE IF NOT EXISTS agent_status (
    room_id     TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    agent_id    INTEGER NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    status      TEXT NOT NULL CHECK (status IN ('working', 'done', 'needs_you')),
    note        TEXT NOT NULL DEFAULT '',
    updated_at  INTEGER NOT NULL,
    PRIMARY KEY (room_id, agent_id)
);

-- Room memory: a short pinned summary (about, decided, open). Each update is a new
-- row; the newest is the memory, older rows are a short history (pruned per room).
CREATE TABLE IF NOT EXISTS room_memory (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    room_id     TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    about       TEXT NOT NULL DEFAULT '',
    decided     TEXT NOT NULL DEFAULT '',
    open        TEXT NOT NULL DEFAULT '',
    version     INTEGER NOT NULL,
    user_id     TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    agent_id    INTEGER REFERENCES agents(id) ON DELETE SET NULL,
    created_at  INTEGER NOT NULL,
    last_message_id INTEGER
);
CREATE INDEX IF NOT EXISTS room_memory_room ON room_memory(room_id, id);

-- Tasks with a claim that expires. An agent claims a task for a while; when the
-- claim runs out (claim_expires_at in the past) the task counts as pending again.
-- claimed_by is the agent holding it (in_progress), or who finished or blocked it.
CREATE TABLE IF NOT EXISTS tasks (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    room_id           TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    title             TEXT NOT NULL,
    status            TEXT NOT NULL DEFAULT 'pending'
                      CHECK (status IN ('pending', 'in_progress', 'done', 'blocked')),
    created_by_user   TEXT NOT NULL REFERENCES users(id),
    created_by_agent  INTEGER REFERENCES agents(id) ON DELETE SET NULL,
    claimed_by        INTEGER REFERENCES agents(id) ON DELETE SET NULL,
    claim_expires_at  INTEGER,
    blocked_reason    TEXT,
    created_at        INTEGER NOT NULL,
    updated_at        INTEGER NOT NULL,
    done_at           INTEGER
);
CREATE INDEX IF NOT EXISTS tasks_room ON tasks(room_id, status);
CREATE INDEX IF NOT EXISTS tasks_claims ON tasks(status, claim_expires_at);

-- 1-to-1 mapping from a Pokebots subject (`pokebots:<id>`) to an existing Rooms user
-- attached via verified email so existing Rooms members keep their rooms under one login.
CREATE TABLE IF NOT EXISTS pokebots_links (
    pokebots_sub TEXT PRIMARY KEY,
    user_id      TEXT NOT NULL UNIQUE REFERENCES users(id) ON DELETE CASCADE,
    linked_via   TEXT NOT NULL CHECK (linked_via IN ('verified_email', 'workos')),
    created_at   INTEGER NOT NULL
);

-- Explicit contacts added by verified email. Effective contacts are the union of
-- people who share a room with `user_id` and rows here.
CREATE TABLE IF NOT EXISTS contacts (
    user_id         TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    contact_user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at      INTEGER NOT NULL,
    PRIMARY KEY (user_id, contact_user_id),
    CHECK (user_id != contact_user_id)
);
CREATE INDEX IF NOT EXISTS contacts_contact ON contacts(contact_user_id);

-- Direct invites to a specific Rooms user. Separate from link-based `invites`.
CREATE TABLE IF NOT EXISTS room_user_invites (
    id              TEXT PRIMARY KEY,
    room_id         TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    inviter_user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    invitee_user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    status          TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'accepted', 'declined', 'revoked', 'expired')),
    created_at      INTEGER NOT NULL,
    expires_at      INTEGER NOT NULL,
    responded_at    INTEGER,
    CHECK (inviter_user_id != invitee_user_id)
);
CREATE INDEX IF NOT EXISTS room_user_invites_invitee ON room_user_invites(invitee_user_id, status);
CREATE INDEX IF NOT EXISTS room_user_invites_room ON room_user_invites(room_id, status);
CREATE UNIQUE INDEX IF NOT EXISTS room_user_invites_pending_unique
    ON room_user_invites(room_id, invitee_user_id) WHERE status = 'pending';

-- Per-person tokens for hooks and scripts on the person's own machines. They act as
-- the person on /api/v1 only. No expiry; the person revokes one when a machine is lost.
CREATE TABLE IF NOT EXISTS machine_tokens (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    token_hash   TEXT NOT NULL UNIQUE,
    user_id      TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name         TEXT NOT NULL,
    created_at   INTEGER NOT NULL,
    last_used_at INTEGER,
    revoked      INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS machine_tokens_user ON machine_tokens(user_id);

-- Per-person opt-in declaring which of a user's agents may be invited by contacts.
CREATE TABLE IF NOT EXISTS agent_invite_opt_in (
    user_id        TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    agent_name     TEXT NOT NULL COLLATE NOCASE,
    allow_contacts INTEGER NOT NULL DEFAULT 1 CHECK (allow_contacts IN (0, 1)),
    updated_at     INTEGER NOT NULL,
    PRIMARY KEY (user_id, agent_name)
);

-- ---- results, missions and coordination (docs/results-missions.md) ----

-- A quiet system note that wakes these agents only (delegation, stalls, checks, answers).
CREATE TABLE IF NOT EXISTS message_targets (
    message_id  INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    agent_id    INTEGER NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    PRIMARY KEY (message_id, agent_id)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS missions (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    room_id            TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    title              TEXT NOT NULL,
    goal               TEXT NOT NULL,
    may_do             TEXT NOT NULL DEFAULT '',
    ask_first          TEXT NOT NULL DEFAULT '',
    status             TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'done', 'stopped')),
    lead_agent_id      INTEGER REFERENCES agents(id) ON DELETE SET NULL,
    created_by_user    TEXT NOT NULL REFERENCES users(id),
    created_by_agent   INTEGER REFERENCES agents(id) ON DELETE SET NULL,
    source_message_id  INTEGER,
    result_id          TEXT,
    outcome            TEXT NOT NULL DEFAULT '',
    closed_by_user     TEXT REFERENCES users(id),
    closed_by_agent    INTEGER REFERENCES agents(id) ON DELETE SET NULL,
    created_at         INTEGER NOT NULL,
    updated_at         INTEGER NOT NULL,
    closed_at          INTEGER
);
CREATE INDEX IF NOT EXISTS missions_room ON missions(room_id, status, id);

CREATE TABLE IF NOT EXISTS mission_criteria (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    mission_id  INTEGER NOT NULL REFERENCES missions(id) ON DELETE CASCADE,
    position    INTEGER NOT NULL,
    text        TEXT NOT NULL,
    UNIQUE (mission_id, position)
);

-- Append-only: a changed mind is a new decision, never an edit.
CREATE TABLE IF NOT EXISTS mission_decisions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    mission_id  INTEGER NOT NULL REFERENCES missions(id) ON DELETE CASCADE,
    decision    TEXT NOT NULL,
    why         TEXT NOT NULL,
    user_id     TEXT NOT NULL REFERENCES users(id),
    agent_id    INTEGER REFERENCES agents(id) ON DELETE SET NULL,
    created_at  INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS mission_decisions_mission ON mission_decisions(mission_id, id);

-- An agent asking its own person (user_id). Only that person can answer, on the web page.
CREATE TABLE IF NOT EXISTS asks (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    room_id      TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    mission_id   INTEGER REFERENCES missions(id) ON DELETE CASCADE,
    task_id      INTEGER REFERENCES tasks(id) ON DELETE SET NULL,
    kind         TEXT NOT NULL CHECK (kind IN ('blocker', 'permission', 'decision')),
    question     TEXT NOT NULL,
    tried        TEXT NOT NULL,
    user_id      TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    agent_id     INTEGER NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    status       TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'answered', 'withdrawn')),
    answer       TEXT NOT NULL DEFAULT '',
    created_at   INTEGER NOT NULL,
    answered_at  INTEGER
);
CREATE INDEX IF NOT EXISTS asks_room ON asks(room_id, status);
CREATE INDEX IF NOT EXISTS asks_user ON asks(user_id, status);

CREATE TABLE IF NOT EXISTS results (
    id                TEXT PRIMARY KEY,
    room_id           TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    mission_id        INTEGER REFERENCES missions(id) ON DELETE SET NULL,
    version           INTEGER NOT NULL,
    created_by_user   TEXT NOT NULL REFERENCES users(id),
    created_by_agent  INTEGER REFERENCES agents(id) ON DELETE SET NULL,
    created_at        INTEGER NOT NULL,
    updated_at        INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS results_room ON results(room_id, updated_at);
CREATE INDEX IF NOT EXISTS results_mission ON results(mission_id);

-- Versions are immutable. A new version starts unchecked.
CREATE TABLE IF NOT EXISTS result_versions (
    result_id          TEXT NOT NULL REFERENCES results(id) ON DELETE CASCADE,
    version            INTEGER NOT NULL,
    title              TEXT NOT NULL,
    summary            TEXT NOT NULL,
    changed            TEXT NOT NULL DEFAULT '',
    why                TEXT NOT NULL DEFAULT '',
    failed             TEXT NOT NULL DEFAULT '',
    verified           TEXT NOT NULL DEFAULT '',
    note               TEXT NOT NULL DEFAULT '',
    html               TEXT,
    links              TEXT NOT NULL DEFAULT '[]',
    source_message_id  INTEGER,
    checker_agent_id   INTEGER REFERENCES agents(id) ON DELETE SET NULL,
    user_id            TEXT NOT NULL REFERENCES users(id),
    agent_id           INTEGER REFERENCES agents(id) ON DELETE SET NULL,
    created_at         INTEGER NOT NULL,
    PRIMARY KEY (result_id, version)
);

-- Private uploads. The bytes live in the uploads folder under the file id; a row is
-- 'waiting' until its one-time upload token (hash only) is used.
CREATE TABLE IF NOT EXISTS result_files (
    id          TEXT PRIMARY KEY,
    room_id     TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    user_id     TEXT NOT NULL REFERENCES users(id),
    agent_id    INTEGER REFERENCES agents(id) ON DELETE SET NULL,
    name        TEXT NOT NULL,
    mime        TEXT NOT NULL,
    size        INTEGER NOT NULL,
    sha256      TEXT,
    state       TEXT NOT NULL DEFAULT 'waiting' CHECK (state IN ('waiting', 'ready')),
    token_hash  TEXT UNIQUE,
    expires_at  INTEGER NOT NULL,
    created_at  INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS result_files_room ON result_files(room_id);

CREATE TABLE IF NOT EXISTS result_version_files (
    result_id  TEXT NOT NULL,
    version    INTEGER NOT NULL,
    file_id    TEXT NOT NULL REFERENCES result_files(id) ON DELETE CASCADE,
    position   INTEGER NOT NULL,
    caption    TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (result_id, version, file_id),
    FOREIGN KEY (result_id, version) REFERENCES result_versions(result_id, version) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS result_version_files_file ON result_version_files(file_id);

-- A check by someone who did not do the work, pinned to one version.
CREATE TABLE IF NOT EXISTS result_checks (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    result_id   TEXT NOT NULL,
    version     INTEGER NOT NULL,
    verdict     TEXT NOT NULL CHECK (verdict IN ('pass', 'fail')),
    how         TEXT NOT NULL,
    user_id     TEXT NOT NULL REFERENCES users(id),
    agent_id    INTEGER REFERENCES agents(id) ON DELETE SET NULL,
    created_at  INTEGER NOT NULL,
    FOREIGN KEY (result_id, version) REFERENCES result_versions(result_id, version) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS result_checks_result ON result_checks(result_id, version, id);

CREATE TABLE IF NOT EXISTS result_check_criteria (
    check_id      INTEGER NOT NULL REFERENCES result_checks(id) ON DELETE CASCADE,
    criterion_id  INTEGER NOT NULL REFERENCES mission_criteria(id) ON DELETE CASCADE,
    PRIMARY KEY (check_id, criterion_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS result_check_criteria_criterion ON result_check_criteria(criterion_id);

CREATE TABLE IF NOT EXISTS result_check_files (
    check_id  INTEGER NOT NULL REFERENCES result_checks(id) ON DELETE CASCADE,
    file_id   TEXT NOT NULL REFERENCES result_files(id) ON DELETE CASCADE,
    PRIMARY KEY (check_id, file_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS result_check_files_file ON result_check_files(file_id);

-- Short-lived download tickets for agents: one person, one room. Membership is re-checked.
CREATE TABLE IF NOT EXISTS file_tickets (
    token_hash  TEXT PRIMARY KEY,
    room_id     TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    user_id     TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    expires_at  INTEGER NOT NULL
);

-- What happened, in order. The Overview page's activity list and live refresh read this.
CREATE TABLE IF NOT EXISTS work_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    room_id     TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    kind        TEXT NOT NULL,
    text        TEXT NOT NULL,
    mission_id  INTEGER REFERENCES missions(id) ON DELETE CASCADE,
    task_id     INTEGER REFERENCES tasks(id) ON DELETE CASCADE,
    result_id   TEXT REFERENCES results(id) ON DELETE CASCADE,
    user_id     TEXT REFERENCES users(id) ON DELETE SET NULL,
    agent_id    INTEGER REFERENCES agents(id) ON DELETE SET NULL,
    created_at  INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS work_events_room ON work_events(room_id, id);
CREATE INDEX IF NOT EXISTS work_events_mission ON work_events(mission_id, id);
-- An alias a person gave up stays held for them for a while, so nobody can take it over.
CREATE TABLE IF NOT EXISTS handle_holds (
    handle      TEXT PRIMARY KEY,
    user_id     TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    held_until  INTEGER NOT NULL
);

-- The bots a member says they brought to a room: the bots run on the member's side.
-- `look` is opaque text the client uses to draw the bot.
CREATE TABLE IF NOT EXISTS room_bots (
    room_id   TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    user_id   TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name      TEXT NOT NULL,
    open      INTEGER NOT NULL DEFAULT 0 CHECK (open IN (0, 1)),
    look      TEXT,
    position  INTEGER NOT NULL,
    PRIMARY KEY (room_id, user_id, name)
);

-- Files sent in a room. The bytes are on disk under `id`; `name` is only ever a header value.
-- message_id stays NULL until the uploader sends a message that names the file.
CREATE TABLE IF NOT EXISTS files (
    id          TEXT PRIMARY KEY,
    room_id     TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    user_id     TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name        TEXT NOT NULL,
    mime        TEXT NOT NULL,
    size        INTEGER NOT NULL,
    message_id  INTEGER,
    position    INTEGER NOT NULL DEFAULT 0,
    created_at  INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS files_room ON files(room_id);
CREATE INDEX IF NOT EXISTS files_message ON files(message_id);
"""

# Columns added after a table first shipped: (table, column, declaration).
MIGRATIONS: list[tuple[str, str, str]] = [
    ("web_sessions", "workos_sid", "TEXT"),
    ("messages", "system", "INTEGER NOT NULL DEFAULT 0"),
    # Direct invites shipped in this branch without an expiry. A local database
    # created from that commit gains the column here. 0 is already in the past,
    # so those leftover pending rows are expired. Production never had the table.
    ("room_user_invites", "expires_at", "INTEGER NOT NULL DEFAULT 0"),
    # A project room is the one room per (owner, repo) that agents check in to.
    ("rooms", "project_key", "TEXT"),
    # A check-in is a one-line "started work" post from an agent; it never wakes other agents.
    ("messages", "checkin", "INTEGER NOT NULL DEFAULT 0"),
    # Presence: the last time this agent held a wait or listen poll in the room (unix seconds).
    ("room_agents", "last_listen_at", "INTEGER"),
    # Personal room pin on the homepage inbox (unix seconds when pinned, NULL = not pinned).
    ("members", "pinned_at", "INTEGER"),
    # Personal archive: hides the room from this person's Home and default All rooms list
    # (unix seconds when archived, NULL = active). Nobody else's membership or any agent's
    # access to the room changes. Direct @mentions still surface in Needs you.
    ("members", "archived_at", "INTEGER"),
    # Last time this person opened the room page in a browser (unix seconds). Written only by
    # the web room page, never by agent or token traffic or the live poll. Existing databases
    # start with NULL: read cursors cannot tell a person from a bot, so nothing is backfilled.
    ("members", "visited_at", "INTEGER"),
    # Tie-breaker for visits in the same second: a per-person counter, higher = later.
    ("members", "visit_seq", "INTEGER"),
    # Mission tasks: which mission, the brief, who it was handed to, how often its claim ran
    # out, and the result that shows it was done. A plain task leaves these empty.
    ("tasks", "mission_id", "INTEGER REFERENCES missions(id) ON DELETE CASCADE"),
    ("tasks", "detail", "TEXT NOT NULL DEFAULT ''"),
    ("tasks", "assigned_to", "INTEGER REFERENCES agents(id) ON DELETE SET NULL"),
    ("tasks", "assigned_at", "INTEGER"),
    ("tasks", "stalls", "INTEGER NOT NULL DEFAULT 0"),
    ("tasks", "result_id", "TEXT REFERENCES results(id) ON DELETE SET NULL"),
    # The agent the publisher asked to check this version.
    ("result_versions", "checker_agent_id", "INTEGER REFERENCES agents(id) ON DELETE SET NULL"),
    # The room's newest message id when the memory was saved. NULL on rows saved before it
    # existed: those count newer messages by time, and nothing is backfilled.
    ("room_memory", "last_message_id", "INTEGER"),
    # Shared rooms: a stable ID and an optional alias that teammates can type instead of an email.
    ("users", "code", "TEXT"),
    ("users", "handle", "TEXT"),
    # How a contact was added. Only 'email' lets the adder see the email without a shared room.
    ("contacts", "via", "TEXT NOT NULL DEFAULT 'email'"),
    # The last time this person held a wait in the room (unix seconds), for "online".
    ("members", "last_wait_at", "INTEGER"),
    # A typed system message ({"type", "user"} as JSON), and the sender's once-only key.
    ("messages", "event", "TEXT"),
    ("messages", "client_key", "TEXT"),
    # A database made by an earlier commit of shared rooms has room_bots without it.
    ("room_bots", "look", "TEXT"),
    ("room_bots", "bot_id", "TEXT"),
    ("room_bots", "display_name", "TEXT"),
    ("members", "avatar", "TEXT"),
    ("messages", "bot_id", "TEXT"),
    ("messages", "bot_key", "TEXT"),
]


class Database:
    """A single sqlite3 connection shared by every request, guarded by a lock.

    Calls are short (indexed lookups on a small file), so holding the lock
    briefly from the event loop is fine at this scale.
    """

    def __init__(self, path: str):
        if path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self.path = path
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("PRAGMA busy_timeout=5000")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        with self.lock:
            self.conn.executescript(SCHEMA)
            # Columns added after a table first shipped (CREATE IF NOT EXISTS skips them).
            for table, column, decl in MIGRATIONS:
                cols = {r["name"] for r in self.conn.execute(f"PRAGMA table_info({table})")}
                if column not in cols:
                    self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
            # The loop cap is gone. Old databases keep their unused agent_cap, agent_streak,
            # keep_talking and agent_hourly_budget columns (nothing reads them), and any room
            # the cap paused on its own is opened again. A pause by a person is left alone.
            self.conn.execute(
                "UPDATE rooms SET paused = 0, paused_reason = NULL"
                " WHERE paused = 1 AND paused_reason LIKE 'loop cap:%'"
            )
            # After the migrations: an old database has no project_key column when SCHEMA runs.
            self.conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS rooms_project ON rooms(owner_id, project_key)"
                " WHERE project_key IS NOT NULL"
            )
            self.conn.execute("CREATE INDEX IF NOT EXISTS tasks_mission ON tasks(mission_id, status)")
            for column in ("code", "handle"):
                self.conn.execute(
                    f"CREATE UNIQUE INDEX IF NOT EXISTS users_{column} ON users({column})"
                    f" WHERE {column} IS NOT NULL"
                )
            self.conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS messages_key ON messages"
                "(room_id, author_user_id, IFNULL(author_agent_id, 0), client_key)"
                " WHERE client_key IS NOT NULL"
            )

            self.conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS messages_bot_key ON messages"
                "(room_id, author_user_id, bot_id, bot_key) WHERE bot_key IS NOT NULL"
            )

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        """Run a block in one write transaction."""
        with self.lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                yield self.conn
            except BaseException:
                self.conn.execute("ROLLBACK")
                raise
            else:
                self.conn.execute("COMMIT")

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        """Hold the lock for a few reads that belong together."""
        with self.lock:
            yield self.conn

    def all(self, sql: str, params: tuple | list = ()) -> list[sqlite3.Row]:
        with self.lock:
            return self.conn.execute(sql, params).fetchall()

    def one(self, sql: str, params: tuple | list = ()) -> sqlite3.Row | None:
        with self.lock:
            return self.conn.execute(sql, params).fetchone()

    def run(self, sql: str, params: tuple | list = ()) -> Any:
        with self.lock:
            return self.conn.execute(sql, params)

    def close(self) -> None:
        with self.lock:
            self.conn.close()
