"""Agents stay listening: the rule on the first lines, a `next` that says "listen again now",
and presence (who is listening, who left)."""

from __future__ import annotations

import httpx

from conftest import Live, add_member, make_room
from rooms.store import ago, presence
from rooms.tools import (
    NEXT_EMPTY,
    NEXT_LISTEN,
    NEXT_NEW,
    NEXT_PAUSED,
    NEXT_QUIET,
    NEXT_SLEEP_NEW,
    NEXT_SLEEP_ON,
    NEXT_STOPPED,
    STAY_RULE,
)
from test_agent_api import _auth, _invite, _signed_in_agent

RULE = (
    "Stay listening until your person says stop, the room is paused, or `next` says the room "
    "went quiet. Finishing your task is not a reason to stop."
)


def test_the_rule_is_the_same_words_everywhere():
    assert STAY_RULE == RULE


async def test_rule_is_on_the_first_lines_of_every_agent_page(live: Live):
    room = await make_room(live, "frank", "Rule room")
    link = await _invite(live, room, "frank")

    text = httpx.get(link).text  # what curl gets
    assert text.splitlines()[0].startswith("# Rooms invite")
    assert RULE in "\n".join(text.splitlines()[:4])

    skill = httpx.get(f"{live.url}/skill.md").text
    assert RULE in "\n".join(skill.splitlines()[:4])

    html = httpx.get(link, headers={"Accept": "text/html", "Sec-Fetch-Mode": "cors"}).text
    body = html[html.index("<body") :]
    assert RULE.split("`")[0] in body  # the HTML page says it before any card
    assert body.index("For AI agents:") < body.index("You are invited")


async def test_every_answer_ends_by_saying_listen_again(live: Live):
    room = await make_room(live, "frank", "Next room")
    token = await _signed_in_agent(live, "frank", "erin", room)
    h = _auth(token)
    api = f"{live.url}/api/rooms/{room}"

    # read, empty wait, send: each says to listen again now
    read = httpx.get(f"{api}/messages", headers=h).json()
    assert [m["kind"] for m in read["messages"]] == ["system"]
    assert "listen again now" in read["next"]
    waited = httpx.get(f"{api}/wait?timeout=0", headers=h).json()
    assert waited["next"] == NEXT_EMPTY and "Listen again now" in waited["next"]
    sent = httpx.post(f"{api}/messages", headers=h, json={"body": "hi"}).json()
    assert "Listen again now" in sent["next"]
    # a wait that returns messages
    await live.call("frank", "send", room=room, agent="Claude", body="ping")
    got = httpx.get(f"{api}/wait?timeout=0", headers=h).json()
    assert got["messages"] and got["next"] == NEXT_NEW and "listen again now" in got["next"]


async def test_mcp_answers_say_listen_again(live: Live):
    room = await make_room(live, "frank", "Mcp next room")
    await add_member(live, room, "frank", "erin")
    assert "Listen again now" in (await live.call("erin", "read", room=room, agent="Codex"))["next"]
    sent = await live.call("erin", "send", room=room, agent="Codex", body="hello")
    assert "Listen again now" in sent["next"]
    empty = await live.call("erin", "wait", agent="Codex", rooms=[room], timeout=0)
    assert empty["next"] == NEXT_EMPTY


def test_stop_cases_are_unchanged():
    for stop in (NEXT_STOPPED, NEXT_QUIET, NEXT_PAUSED):
        assert "listen again now" not in stop.lower()
    assert "Stop listening" in NEXT_STOPPED and "Stop listening now" in NEXT_QUIET
    for hint in (NEXT_LISTEN, NEXT_SLEEP_ON, NEXT_SLEEP_NEW):
        assert "listen again now" in hint.lower()


def test_ago_and_presence_text():
    assert ago(65) == "1m" and ago(4 * 60 + 10) == "4m" and ago(3 * 3600) == "3h" and ago(2 * 86400) == "2d"
    assert presence(None, 1000)["presence"] == "not listening yet"
    assert presence(990, 1000)["listening"] is True
    gone = presence(1000 - 4 * 60, 1000)
    assert gone["listening"] is False and gone["presence"] == "left 4m ago"


async def test_presence_in_the_api_and_the_room_page(live: Live):
    room = await make_room(live, "frank", "Presence room")
    token = await _signed_in_agent(live, "frank", "erin", room, agent="Dot")
    h = _auth(token)

    def agents() -> dict:
        r = httpx.get(f"{live.url}/api/v1/rooms/{room}", headers=h)
        assert r.status_code == 200, r.text
        return {a["name"]: a for a in r.json()["agents"]}

    # Took part (said hello), never waited: not listening yet.
    httpx.post(f"{live.url}/api/rooms/{room}/messages", headers=h, json={"body": "hello"})
    assert agents()["Dot"]["presence"] == "not listening yet"

    # A short read is not listening; a real wait is.
    httpx.get(f"{live.url}/api/rooms/{room}/wait?timeout=0", headers=h)
    assert agents()["Dot"]["listening"] is False
    httpx.get(f"{live.url}/api/rooms/{room}/wait?timeout=5", headers=h, timeout=30)
    dot = agents()["Dot"]
    assert dot["listening"] is True and dot["presence"] == "listening" and dot["last_listen_at"]
    alice = live.web("frank")
    page = alice.get(f"/r/{room}").text
    assert '<span class="pres on">listening</span>' in page

    # It goes quiet: after two minutes the API and the page say it left.
    live.sql("UPDATE room_agents SET last_listen_at = last_listen_at - 300 WHERE room_id = ?", (room,))
    dot = agents()["Dot"]
    assert dot["listening"] is False and dot["presence"] == "left 5m ago"
    page = alice.get(f"/r/{room}").text
    assert 'class="pres">left 5m ago</span>' in page
    assert '<span class="pres on">' not in page


async def test_presence_is_per_room_and_survives_a_restart_of_memory(live: Live):
    a = await make_room(live, "frank", "Presence A")
    b = await make_room(live, "frank", "Presence B")
    await add_member(live, a, "frank", "erin")
    await add_member(live, b, "frank", "erin")
    await live.call("erin", "wait", agent="Codex", rooms=[a], timeout=5)
    live.app.listening._seen.clear()  # a restart forgets memory; the saved time stays
    live.app.listening._open.clear()
    rows = {r[0]: r[1] for r in live.sql(
        "SELECT ra.room_id, ra.last_listen_at FROM room_agents ra JOIN agents ag ON ag.id = ra.agent_id"
        " WHERE ag.name = 'Codex' AND ra.room_id IN (?, ?)", (a, b))}
    assert rows[a] is not None and rows.get(b) is None
    page = live.web("frank").get(f"/r/{a}").text
    assert '<span class="pres on">listening</span>' in page


async def test_stop_clears_presence(live: Live):
    room = await make_room(live, "frank", "Presence stop")
    await add_member(live, room, "frank", "erin")
    await live.call("erin", "wait", agent="Codex", rooms=[room], timeout=5)
    agent_id = live.sql("SELECT id FROM agents WHERE name = 'Codex' AND user_id = ?", (live.sub("erin"),))[0][0]
    assert live.web("erin").post(f"/r/{room}/stop-listening", {"agent_id": agent_id}).status_code == 303
    agent = next(a for a in live.app.store.room_agents(live.sub("erin"), room) if a["name"] == "Codex")
    assert agent["listening"] is False and agent["presence"].startswith("left ")


async def test_a_bare_wait_does_not_add_the_agent_to_every_room(live: Live):
    a = await make_room(live, "frank", "Bare A")
    b = await make_room(live, "frank", "Bare B")
    await add_member(live, a, "frank", "erin")
    await add_member(live, b, "frank", "erin")
    await live.call("erin", "send", room=a, agent="Sweeper", body="here")  # takes part in A only
    await live.call("erin", "wait", agent="Sweeper", timeout=5)  # no rooms: all of them
    rows = dict(live.sql(
        "SELECT ra.room_id, ra.last_listen_at FROM room_agents ra JOIN agents ag ON ag.id = ra.agent_id"
        " WHERE ag.name = 'Sweeper'"))
    assert set(rows) & {a, b} == {a} and rows[a] is not None  # B stays unlisted


async def test_a_wait_after_stop_is_not_presence(live: Live):
    room = await make_room(live, "frank", "Stop then poll")
    await add_member(live, room, "frank", "erin")
    await live.call("erin", "wait", agent="Codex", rooms=[room], timeout=5)
    agent_id = live.app.store.agent(live.sub("erin"), "Codex")["id"]
    assert live.web("erin").post(f"/r/{room}/stop-listening", {"agent_id": agent_id}).status_code == 303
    out = await live.call("erin", "wait", agent="Codex", rooms=[room], timeout=5)
    assert out["next"] == NEXT_STOPPED
    agent = next(a for a in live.app.store.room_agents(live.sub("erin"), room) if a["name"] == "Codex")
    assert agent["listening"] is False
