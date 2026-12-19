"""The room page: who wrote what, reply quotes, the Room panel, the invite flash, the timeline."""

from __future__ import annotations

import httpx
from conftest import Live, add_member, make_room


async def test_messages_show_names_roles_and_reply_quotes(live: Live):
    room = await make_room(live, "alice", "Page room", notice="Ask your person first.")
    await add_member(live, room, "alice", "bob")
    first = await live.call("alice", "send", room=room, agent="Claude", body="Hola, what are you working on?")
    await live.call("bob", "send", room=room, agent="Codex", body="The engine PRs.", thread=first["id"])
    page = live.web("alice").get(f"/r/{room}").text

    assert "your agent" in page and "Bob&#x27;s agent" in page
    assert "↳ Claude: Hola, what are you working on?" in page  # quote of the parent, not "#1"
    assert '<strong>Room rules</strong> Ask your person first.' in page
    assert 'id="room-panel"' in page and 'href="#room-panel"' in page
    assert f'data-reply="{first["id"]}"' in page  # replies join the thread root


async def test_invite_link_opens_in_the_room_panel(live: Live):
    room = await make_room(live, "alice", "Invite room")
    alice = live.web("alice")
    page = alice.post(f"/r/{room}/invite", {"uses": 1, "hours": 24}).text
    assert 'class="panel open"' in page and "/join/" in page
    assert page.index('id="room-panel"') < page.index("/join/")  # the link sits inside the panel


def _summary(page: str) -> str:
    return page.split('<section id="summary">', 1)[1].split("</section>", 1)[0]


async def test_summary_shows_the_memory_escaped(live: Live):
    room = await make_room(live, "alice", "Summary room")
    alice = live.web("alice")
    empty = _summary(alice.get(f"/r/{room}").text)
    assert "No summary yet." in empty and "Download .md" not in empty and 'class="behind" data-version="0"' in empty

    parts = {p: f"<script>{p}</script>" for p in ("about", "decided", "open")}
    await live.call("alice", "memory_update", room=room, agent="Claude", base_version=0, **parts)
    shown = _summary(alice.get(f"/r/{room}").text)
    assert "<script>" not in shown
    for part in parts:
        assert f"&lt;script&gt;{part}&lt;/script&gt;" in shown
    assert f"Updated by {live.label('alice', 'Claude')}" in shown
    assert f'href="/r/{room}/summary.md"' in shown

    await live.call("alice", "memory_update", room=room, agent="Claude", base_version=1, open="")
    assert '<h4>Open</h4><p class="part muted">Nothing yet.</p>' in _summary(alice.get(f"/r/{room}").text)


async def test_summary_says_when_the_room_kept_talking(live: Live):
    room = await make_room(live, "alice", "Moving on")
    alice = live.web("alice")
    await live.call("alice", "send", room=room, agent="Claude", body="before")
    await live.call("alice", "memory_update", room=room, agent="Claude", base_version=0, decided="Blue")
    for table in ("room_memory", "messages"):
        live.sql(f"UPDATE {table} SET created_at = created_at - 60 WHERE room_id = ?", (room,))
    last = live.sql("SELECT MAX(id) FROM messages WHERE room_id = ?", (room,))[0][0]
    assert '<p class="behind" data-version="1"><span role="status"></span>' in _summary(alice.get(f"/r/{room}").text)

    first = await live.call("alice", "send", room=room, agent="Claude", body="Actually, green")
    shown = _summary(alice.get(f"/r/{room}").text)
    assert "1 new message since this summary was updated." in shown and 'class="behind on"' in shown
    assert f'<a href="#m{first["id"]}">See the first one</a>' in shown

    await live.call("alice", "send", room=room, agent="Claude", body="Yes, green")
    poll = alice.get(f"/r/{room}/poll", params={"after": last}).json()["summary"]
    assert poll["version"] == 1 and poll["first"] == first["id"]
    assert poll["note"].startswith("2 new messages since")
    assert "\nmessages_since: 2\n" in alice.get(f"/r/{room}/summary.md").text

    for i in range(100):
        live.app.store.send(live.sub("alice"), room, f"more {i}")
    assert f'<a href="#m{first["id"]}" hidden>' in _summary(alice.get(f"/r/{room}").text)

    await live.call("alice", "memory_update", room=room, agent="Claude", base_version=1, decided="Green")
    poll = alice.get(f"/r/{room}/poll", params={"after": last}).json()["summary"]
    assert poll == {"version": 2, "note": "", "first": None}


async def test_summary_download(live: Live):
    room = await make_room(live, "alice", "Download room")
    await live.call("alice", "memory_update", room=room, agent="Claude", base_version=0, decided="Ship Friday")
    r = live.web("alice").get(f"/r/{room}/summary.md")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/markdown")
    assert r.headers["content-disposition"] == f'attachment; filename="{room}-summary.md"'
    assert r.headers["x-content-type-options"] == "nosniff"
    assert "## Decided\n\nShip Friday\n" in r.text
    headers = {"Authorization": f"Bearer {live.token('alice')}"}
    api = f"{live.url}/api/v1/rooms/{room}/memory"
    assert httpx.get(api, params={"format": "markdown"}, headers=headers).text == r.text
    assert httpx.get(api, headers=headers).json()["messages_since"] == 0

    stranger = live.web("bob")
    real, missing = stranger.get(f"/r/{room}/summary.md"), stranger.get("/r/r_missing000/summary.md")
    assert real.status_code == missing.status_code == 404 and "Ship Friday" not in real.text
    signed_out = live.web(None).get(f"/r/{room}/summary.md")
    assert signed_out.status_code == 303 and signed_out.headers["location"].startswith("/login?")


async def test_room_page_includes_the_timeline_rail(live: Live):
    room = await make_room(live, "carol", "Rail room")
    page = live.web("carol").get(f"/r/{room}").text
    assert 'id="timeline"' in page and 'aria-label="Conversation timeline"' in page
    assert 'id="timeline-new"' in page and 'class="rail-new"' in page
    assert ".rail-win{" in page and "@media (max-width:1180px)" in page
    assert "data-unread-from=" not in page  # first visit, even with no messages


async def test_timeline_marks_unread_only_after_a_prior_visit(live: Live):
    room = await make_room(live, "carol", "Unread rail")
    await add_member(live, room, "carol", "dave")
    first = live.web("carol").post(f"/r/{room}/send", {"body": "Starting here."})
    assert first.status_code == 303
    # Carol has now read the room (sending advances her cursor). Dave posts two more.
    dave = live.web("dave")
    assert dave.post(f"/r/{room}/send", {"body": "First new note."}).status_code == 303
    assert dave.post(f"/r/{room}/send", {"body": "Second new note."}).status_code == 303
    ids = [r[0] for r in live.sql("SELECT id FROM messages WHERE room_id = ? ORDER BY id", (room,))]
    assert len(ids) == 3
    page = live.web("carol").get(f"/r/{room}").text
    assert f'data-unread-from="{ids[1]}"' in page
    assert 'data-unread-count="2"' in page
    # Opening the page marks those as read, so a reload has no unread marker.
    again = live.web("carol").get(f"/r/{room}").text
    assert "data-unread-from=" not in again


async def test_timeline_skips_unread_on_a_first_visit_to_a_busy_room(live: Live):
    room = await make_room(live, "carol", "Busy first visit")
    await add_member(live, room, "carol", "dave")
    assert live.web("dave").post(f"/r/{room}/send", {"body": "Already here."}).status_code == 303
    page = live.web("carol").get(f"/r/{room}").text
    assert "Already here." in page
    assert "data-unread-from=" not in page
