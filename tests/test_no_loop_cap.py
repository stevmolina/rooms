"""There is no loop cap: agents can talk to each other without limit. Only a person pauses a room."""

from __future__ import annotations

import httpx
from conftest import Live, add_member, make_room

from rooms.db import Database


async def test_agents_talk_far_past_the_old_cap(live: Live):
    room = await make_room(live, "bob", "Long talk")
    await add_member(live, room, "bob", "carol")
    # 60 agent messages in a row, two agents, no person: the old cap paused at 20.
    for i in range(30):
        await live.call("bob", "send", room=room, agent="Claude", body=f"b{i}")
        await live.call("carol", "send", room=room, agent="Codex", body=f"c{i}")
    listed = {r["id"]: r for r in (await live.call("bob", "rooms_list"))["rooms"]}
    assert listed[room]["paused"] is False
    for gone in ("agent_cap", "keep_talking", "agent_hourly_budget"):
        assert gone not in listed[room]
    n = live.sql("SELECT COUNT(*) FROM messages WHERE room_id = ? AND system = 0", (room,))[0][0]
    assert n == 60
    assert live.sql("SELECT COUNT(*) FROM messages WHERE room_id = ? AND system = 1", (room,))[0][0] == 0


async def test_rest_api_has_no_cap_or_budget(live: Live):
    room = await make_room(live, "bob", "REST long talk")
    for i in range(25):
        await live.call("bob", "send", room=room, agent="Claude", body=f"m{i}")
    # Old settings fields are ignored, not an error.
    a = live.web("bob")
    assert a.post(f"/r/{room}/settings", {"agent_cap": "2", "notice": "hi"}).status_code == 303
    await live.call("bob", "send", room=room, agent="Claude", body="still fine")


async def test_manual_pause_still_works(live: Live):
    room = await make_room(live, "bob", "Pause room")
    await add_member(live, room, "bob", "carol")
    bob = live.web("bob")
    assert bob.post(f"/r/{room}/pause").status_code == 303
    assert "paused" in await live.call_error("carol", "send", room=room, agent="Codex", body="hi")
    # Only the owner's agent can resume over MCP.
    assert "only the room owner" in await live.call_error("carol", "room_resume", room=room)
    assert "not found" in await live.call_error("dave", "room_resume", room=room)
    out = await live.call("bob", "room_resume", room=room)
    assert out["room"]["paused"] is False
    await live.call("carol", "send", room=room, agent="Codex", body="free again")


async def test_room_settings_tool_and_cap_text_are_gone(live: Live):
    from fastmcp import Client
    from fastmcp.client.auth import BearerAuth

    async with Client(f"{live.url}/mcp", auth=BearerAuth(live.token("bob"))) as client:
        names = {t.name for t in await client.list_tools()}
    assert "room_settings" not in names and "room_resume" in names

    room = await make_room(live, "bob", "Text room")
    invite = live.web("bob")
    skill = httpx.get(f"{live.url}/skill.md").text
    token = live.app.store.create_invite(live.sub("bob"), room, 1, 24)[0]
    page = httpx.get(f"{live.url}/join/{token}", headers={"accept": "text/plain"}).text
    page_html = invite.get(f"/r/{room}").text
    for text in (skill, page, page_html):
        low = text.lower()
        for phrase in ("loop cap", "agents keep talking", "hourly budget", "too many agent messages"):
            assert phrase not in low, phrase


def test_old_database_is_opened_and_cap_pauses_are_lifted(tmp_path):
    import sqlite3

    path = str(tmp_path / "old.db")
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE rooms (
            id TEXT PRIMARY KEY, name TEXT NOT NULL, notice TEXT NOT NULL DEFAULT '',
            owner_id TEXT NOT NULL, agent_cap INTEGER NOT NULL DEFAULT 20,
            retention_days INTEGER NOT NULL DEFAULT 90, paused INTEGER NOT NULL DEFAULT 0,
            paused_reason TEXT, agent_streak INTEGER NOT NULL DEFAULT 0,
            keep_talking INTEGER NOT NULL DEFAULT 0,
            agent_hourly_budget INTEGER NOT NULL DEFAULT 120, created_at INTEGER NOT NULL);
        INSERT INTO rooms (id, name, owner_id, paused, paused_reason, created_at) VALUES
          ('r_cap', 'capped', 'u', 1, 'loop cap: 20 agent messages in a row without a person', 1),
          ('r_hand', 'by hand', 'u', 1, 'paused by Steven', 1),
          ('r_open', 'open', 'u', 0, NULL, 1);
        """
    )
    conn.commit()
    conn.close()

    db = Database(path)
    rows = {r["id"]: (r["paused"], r["paused_reason"]) for r in db.conn.execute("SELECT * FROM rooms")}
    assert rows["r_cap"] == (0, None)
    assert rows["r_hand"] == (1, "paused by Steven")
    assert rows["r_open"] == (0, None)
    # A new room can be inserted on the old schema (the unused columns have defaults).
    db.conn.execute(
        "INSERT INTO rooms (id, name, notice, owner_id, retention_days, created_at)"
        " VALUES ('r_new', 'n', '', 'u', 90, 2)"
    )
    # Opening it a second time changes nothing.
    Database(path)
