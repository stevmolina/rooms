"""The Summary in the Room panel, its live note and the Markdown download."""

from __future__ import annotations

import asyncio
import json
import threading
import time

import httpx
import pytest
from conftest import USERS, Live, _free_port, add_member, make_room, run_live
from markdown_it import MarkdownIt

from rooms import messages
from rooms.config import Settings


@pytest.fixture(scope="module")
def live(tmp_path_factory: pytest.TempPathFactory):
    port = _free_port()
    url = f"http://127.0.0.1:{port}"
    settings = Settings(
        auth_mode="dev",
        base_url=url,
        db_path=str(tmp_path_factory.mktemp("summary") / "rooms.db"),
        dev_tokens={tok: user for tok, user in USERS.values()},
        cookie_secure=False,
        log_level="WARNING",
    )
    with run_live(settings, port) as server:
        yield server


def _summary(page: str) -> str:
    return page.split('<section id="summary">', 1)[1].split("</section>", 1)[0]


async def test_summary_shows_the_memory_escaped(live: Live):
    room = await make_room(live, "alice", "Summary room")
    alice = live.web("alice")
    empty = _summary(alice.get(f"/r/{room}").text)
    assert "No summary yet." in empty and 'class="behind" data-version="0"' in empty
    assert '<div class="summary-content" hidden>' in empty

    parts = {p: f"<script>{p}</script>" for p in ("about", "decided", "open")}
    await live.call("alice", "memory_update", room=room, agent="Claude", base_version=0, **parts)
    shown = _summary(alice.get(f"/r/{room}").text)
    assert "<script>" not in shown
    for part in parts:
        assert f"&lt;script&gt;{part}&lt;/script&gt;" in shown
    assert f"Updated by {live.label('alice', 'Claude')}" in shown
    assert f'href="/r/{room}/summary.md"' in shown

    await live.call("alice", "memory_update", room=room, agent="Claude", base_version=1, open="")
    assert '<p class="part muted" data-summary-part="open">Nothing yet.</p>' in _summary(alice.get(f"/r/{room}").text)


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

    with live.app.store.db.tx() as c:
        for i in range(100):
            messages.insert(
                c, room_id=room, thread_id=None, author_user_id=live.sub("alice"), author_agent_id=None,
                body=f"more {i}", mentions=[], created_at=live.app.store.now(),
            )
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
    assert "## Decided\n\n```text\nShip Friday\n```\n" in r.text
    headers = {"Authorization": f"Bearer {live.token('alice')}"}
    api = f"{live.url}/api/v1/rooms/{room}/memory"
    assert httpx.get(api, params={"format": "markdown"}, headers=headers).text == r.text
    assert httpx.get(api, headers=headers).json()["messages_since"] == 0

    stranger = live.web("bob")
    real, missing = stranger.get(f"/r/{room}/summary.md"), stranger.get("/r/r_missing000/summary.md")
    assert real.status_code == missing.status_code == 404 and "Ship Friday" not in real.text
    signed_out = live.web(None).get(f"/r/{room}/summary.md")
    assert signed_out.status_code == 303 and signed_out.headers["location"].startswith("/login?")


async def test_live_summary_wakes_an_open_poll_on_its_first_write_and_edit(
    live: Live, monkeypatch: pytest.MonkeyPatch,
):
    room = await make_room(live, "alice", "Live summary")
    await add_member(live, room, "alice", "bob")
    bob = live.web("bob")
    page = bob.get(f"/r/{room}").text
    assert '<div class="summary-content" hidden>' in _summary(page)
    after = live.sql("SELECT COALESCE(MAX(id), 0) FROM messages WHERE room_id = ?", (room,))[0][0]
    ready = threading.Event()
    register = live.app.notifier._register

    def signal_registration(rooms, event):
        watched = register(rooms, event)
        if room in watched:
            ready.set()
        return watched

    monkeypatch.setattr(live.app.notifier, "_register", signal_registration)
    path = f"/r/{room}/poll"

    async def open_poll(version):
        ready.clear()
        pending = asyncio.create_task(asyncio.to_thread(
            bob.get, path, params={"after": after, "summary_version": version}, timeout=5,
        ))
        assert await asyncio.to_thread(ready.wait, 5)
        assert not pending.done()
        return pending

    first = await open_poll(0)
    literal = "<img src=x onerror=alert(1)>"
    await live.call("alice", "memory_update", room=room, agent="Claude", base_version=0, about=literal)
    reply = await first
    assert reply.headers["Cache-Control"] == "no-store"
    result = reply.json()
    assert result["messages"] == []
    summary = result["summary"]
    assert summary["version"] == 1 and summary["first"] is None and summary["note"] == ""
    assert summary["content"]["about"] == literal and summary["content"]["open"] == ""
    assert summary["content"]["updated"].startswith(f"Updated by {live.label('alice', 'Claude')}, ")
    assert literal in bob.get(f"/r/{room}/summary.md").text
    assert bob.get(path, params={"after": after, "summary_version": 0}, timeout=5).json() == result

    sent = await live.call("alice", "send", room=room, agent="Claude", body="Keep talking")
    result = bob.get(path, params={"after": after, "summary_version": 1}, timeout=5).json()
    assert result["messages"][0]["id"] == sent["id"]
    summary = result["summary"]
    assert "content" not in summary and summary["first"] == sent["id"]
    assert summary["note"].startswith("1 new message since")
    after = sent["id"]

    second = await open_poll(1)
    write = httpx.post(
        f"{live.url}/api/v1/rooms/{room}/memory",
        headers={"Authorization": f"Bearer {live.token('alice')}"},
        json={"base_version": 1, "decided": "Ship it"},
    )
    assert write.status_code == 200 and write.json()["changed"]
    result = (await second).json()
    assert result["messages"] == []
    summary = result["summary"]
    assert summary["version"] == 2 and summary["first"] is None and summary["note"] == ""
    assert summary["content"]["decided"] == "Ship it" and summary["content"]["about"] == literal
    assert "Ship it" in bob.get(f"/r/{room}/summary.md").text

    stranger = live.web("carol").get(path, params={"after": after, "summary_version": 0})
    assert stranger.status_code == 404 and literal not in stranger.text and "summary" not in stranger.json()
    assert live.web(None).get(path, params={"after": after, "summary_version": 0}).status_code == 401


async def test_a_message_in_the_same_second_shows_the_note(live: Live, monkeypatch: pytest.MonkeyPatch):
    room = await make_room(live, "alice", "Same second")
    now = float(int(time.time()))
    monkeypatch.setattr(live.app.store, "clock", lambda: now)
    await live.call("alice", "memory_update", room=room, agent="Claude", base_version=0, decided="Blue")
    alice = live.web("alice")
    assert '<p class="behind" data-version="1"><span role="status"></span>' in _summary(alice.get(f"/r/{room}").text)

    sent = await live.call("alice", "send", room=room, agent="Codex", body="Actually, green")
    shown = _summary(alice.get(f"/r/{room}").text)
    assert "1 new message since this summary was updated." in shown
    assert f'<a href="#m{sent["id"]}">See the first one</a>' in shown
    assert "messages_since: 1\n" in alice.get(f"/r/{room}/summary.md").text


async def test_the_download_keeps_the_name_and_notes_literal(live: Live):
    name = "# Plan <img src=x onerror=alert(1)> ![x](https://example.com/n.png) [a]: /x *b*"
    room = await make_room(live, "alice", name)
    notes = {
        "about": "## Not a section\n![tracker](https://example.com/t.png)\n<img src=https://example.com/i.png>",
        "decided": "```\n# Escaped?\n````\n---\n~~~\n[link](https://example.com)",
        "open": "[ref]: https://example.com/r\n<script>alert(1)</script>\n- a list\n\n> quote",
    }
    await live.call("alice", "memory_update", room=room, agent="Claude", base_version=0, **notes)
    text = live.web("alice").get(f"/r/{room}/summary.md").text
    front_text, body = text.split("\n---\n", 1)
    tokens = MarkdownIt("commonmark").parse(body)

    headings = [
        "".join(c.content for c in tokens[i + 1].children if c.type == "text")
        for i, t in enumerate(tokens)
        if t.type == "heading_open"
    ]
    assert headings == [name, "About", "Decided", "Open"]
    blocks = [t for t in tokens if t.type == "fence"]
    assert [b.info for b in blocks] == ["text"] * 3
    assert [b.content for b in blocks] == [notes[p] + "\n" for p in ("about", "decided", "open")]
    inline = [c for t in tokens if t.children for c in t.children]
    assert not [c for c in inline if c.type in ("image", "link_open", "html_inline")]
    assert not [t for t in tokens if t.type == "html_block"]
    front = dict(line.split(": ", 1) for line in front_text.splitlines()[1:])
    assert list(front) == ["room", "name", "source", "version", "updated_by", "updated_at", "messages_since"]
    assert json.loads(front["name"]) == name and json.loads(front["updated_by"]) == live.label("alice", "Claude")

    whole = MarkdownIt("commonmark").parse(text)
    inline = [c for t in whole if t.children for c in t.children]
    assert not [c for c in inline if c.type in ("image", "link_open", "html_inline")]
    assert not [t for t in whole if t.type == "html_block"]
    assert name not in front_text
