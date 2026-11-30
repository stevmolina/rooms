"""Project rooms, machine tokens and loop-cap-exempt check-ins."""

from __future__ import annotations

import uuid

import httpx
import pytest
from conftest import Live, add_member

from rooms import messages
from rooms.store import PROJECT_NOTICE, Invalid, normalize_project_key


def api(live: Live, who: str = "erin", token: str | None = None) -> httpx.Client:
    return httpx.Client(
        base_url=live.url + "/api/v1",
        headers={"Authorization": f"Bearer {token or live.token(who)}"},
    )


def ensure(live: Live, who: str) -> str:
    """Make sure the person exists (a user row is created on first sign-in) and return their id."""
    from conftest import USERS

    dev = USERS[who][1]
    live.app.store.ensure_user(dev.sub, dev.email, dev.name)
    return dev.sub


def fresh_key() -> str:
    return "proj-" + uuid.uuid4().hex[:10]


def machine_token(live: Live, who: str = "erin", name: str = "mac") -> tuple[str, dict]:
    with api(live, who) as a:
        r = a.post("/me/machine-tokens", json={"name": name})
        assert r.status_code == 200, r.text
        return r.json()["token"], r.json()["machine_token"]


# ---- the key ------------------------------------------------------------


def test_normalize_project_key():
    for value in (
        "pokebots",
        "Pokebots",
        " stevmolina/pokebots ",
        "https://github.com/stevmolina/pokebots.git",
        "https://github.com/stevmolina/pokebots/",
        "git@github.com:stevmolina/pokebots.git",
        "ssh://git@github.com/stevmolina/pokebots.git",
    ):
        assert normalize_project_key(value) == "pokebots", value
    assert normalize_project_key("~/.agents") == "agents"
    assert normalize_project_key("a/.agents") == "agents"
    assert normalize_project_key("my_repo.v2-x") == "my_repo.v2-x"
    for bad in ("", "   ", "a b", "-x", "/", "x" * 65, "repo$", None):
        with pytest.raises(Invalid, match="project key must be a repo name"):
            normalize_project_key(bad)


# ---- project room -------------------------------------------------------


async def test_project_room_is_one_per_owner_and_key(live: Live):
    key = fresh_key()
    with api(live, "erin") as a, api(live, "dave") as d:
        first = a.post("/project-room", json={"key": key})
        assert first.status_code == 200, first.text
        out = first.json()
        assert out["created"] is True and out["messages"] == [] and out["last_id"] == 0
        room = out["room"]
        assert room["name"] == key and room["project_key"] == key and room["role"] == "owner"
        assert room["notice"] == PROJECT_NOTICE.format(key=key)
        for form in (key.upper(), f"erin/{key}", f"https://github.com/erin/{key}.git", f"git@github.com:erin/{key}.git"):
            again = a.post("/project-room", json={"key": form}).json()
            assert again["created"] is False and again["room"]["id"] == room["id"], form
        other = d.post("/project-room", json={"key": key}).json()
        assert other["created"] is True and other["room"]["id"] != room["id"]
        bad = a.post("/project-room", json={"key": "not a repo!"})
        assert bad.status_code == 400
        assert "project key must be a repo name" in bad.json()["error"]["message"]
        assert a.post("/project-room", json={}).status_code == 400
    # Normal rooms report no project key.
    rooms = (await live.call("erin", "rooms_list"))["rooms"]
    assert next(r for r in rooms if r["id"] == room["id"])["project_key"] == key
    made = await live.call("erin", "room_create", name="Plain")
    assert made["room"]["project_key"] is None


async def test_project_room_since_limit_and_no_cursor_move(live: Live):
    key = fresh_key()
    store = live.app.store
    first = store.project_room(live.sub("erin"), key)
    room = first["room"]["id"]
    ids = []
    for i in range(5):
        ids.append((await live.call("erin", "send", room=room, agent="Claude", body=f"m{i}"))["id"])
    await add_member(live, room, "erin", "frank")
    store.send(live.sub("frank"), room, "from a person")
    cursors_before = live.sql("SELECT reader, last_id FROM cursors WHERE room_id = ? ORDER BY reader", (room,))
    unread_before = (await live.call("frank", "rooms_list", agent="Codex"))["rooms"]
    unread_before = next(r for r in unread_before if r["id"] == room)["unread"]

    with api(live, "erin") as a:
        latest = a.post("/project-room", json={"key": key, "limit": 3}).json()
        assert [m["body"] for m in latest["messages"]] == ["m3", "m4", "from a person"]
        assert latest["last_id"] == latest["messages"][-1]["id"]
        newer = a.post("/project-room", json={"key": key, "since": ids[2]}).json()
        assert [m["body"] for m in newer["messages"]] == ["m3", "m4", "from a person"]
        assert a.post("/project-room", json={"key": key, "since": latest["last_id"]}).json()["messages"] == []
        assert len(a.post("/project-room", json={"key": key, "limit": 500}).json()["messages"]) == 6
        assert a.post("/project-room", json={"key": key, "since": "x"}).status_code == 400

    assert live.sql("SELECT reader, last_id FROM cursors WHERE room_id = ? ORDER BY reader", (room,)) == cursors_before
    unread_after = (await live.call("frank", "rooms_list", agent="Codex"))["rooms"]
    assert next(r for r in unread_after if r["id"] == room)["unread"] == unread_before


async def test_project_room_includes_checkins_and_system_notes(live: Live):
    key = fresh_key()
    room = live.app.store.project_room(live.sub("erin"), key)["room"]["id"]
    await live.call("erin", "send", room=room, agent="Claude", body="started: x", checkin=True)
    out = await live.call("erin", "project_room", key=key)
    assert out["created"] is False and out["room"]["id"] == room
    assert [(m["body"], m["checkin"]) for m in out["messages"]] == [("started: x", True)]
    assert "send(..., checkin=true)" in out["next"]


async def test_project_room_restores_missing_membership(live: Live):
    key = fresh_key()
    room = live.app.store.project_room(live.sub("erin"), key)["room"]["id"]
    live.sql("DELETE FROM members WHERE room_id = ? AND user_id = ?", (room, live.sub("erin")))
    out = live.app.store.project_room(live.sub("erin"), key)
    assert out["created"] is False and out["room"]["id"] == room and out["room"]["role"] == "owner"


async def test_project_rooms_do_not_count_toward_owned_cap(live: Live, monkeypatch: pytest.MonkeyPatch):
    store = live.app.store
    uid = ensure(live, "carol")
    owned = live.sql(
        "SELECT COUNT(*) FROM members m JOIN rooms r ON r.id = m.room_id"
        " WHERE m.user_id = ? AND m.role = 'owner' AND r.project_key IS NULL",
        (uid,),
    )[0][0]
    monkeypatch.setattr("rooms.store.MAX_OWNED_ROOMS", owned + 1)
    member_of = live.sql(
        "SELECT COUNT(*) FROM members m JOIN rooms r ON r.id = m.room_id"
        " WHERE m.user_id = ? AND r.project_key IS NULL",
        (uid,),
    )[0][0]
    monkeypatch.setattr("rooms.store.MAX_MEMBERSHIPS", member_of + 1)
    for _ in range(3):
        store.project_room(uid, fresh_key())
    store.create_room(uid, "fits")
    with pytest.raises(Invalid, match="you own"):
        store.create_room(uid, "too many")
    monkeypatch.setattr("rooms.store.MAX_PROJECT_ROOMS", 3)
    with pytest.raises(Invalid, match="project rooms already"):
        store.project_room(uid, fresh_key())


# ---- machine tokens -----------------------------------------------------


async def test_machine_token_lifecycle(live: Live):
    token, row = machine_token(live, "frank", "contabo")
    assert token.startswith("rm_") and row["name"] == "contabo"
    stored = live.sql("SELECT token_hash FROM machine_tokens WHERE id = ?", (row["id"],))[0][0]
    assert stored != token and token not in stored

    key = fresh_key()
    with api(live, token=token) as m:
        out = m.post("/project-room", json={"key": key})
        assert out.status_code == 200, out.text
        room = out.json()["room"]["id"]
        # The room belongs to the person, found by their own sign-in token too.
        with api(live, "frank") as person:
            assert person.post("/project-room", json={"key": key}).json()["room"]["id"] == room
        sent = m.post(f"/rooms/{room}/messages?agent=Claude", json={"body": "hi from a hook"})
        assert sent.status_code == 200, sent.text
        assert sent.json()["message"]["author"] == live.label("frank", "Claude")
        as_person = m.post(f"/rooms/{room}/messages", json={"body": "person voice"})
        assert as_person.json()["message"]["author"] == live.label("frank")
        got = m.get(f"/rooms/{room}/messages", params={"agent": "Claude", "since": 0}).json()["messages"]
        assert [x["body"] for x in got] == ["hi from a hook", "person voice"]
        assert m.get("/me").json()["user"]["id"] == live.sub("frank")
        assert m.get(f"/rooms/{room}/wait", params={"agent": "Claude", "timeout": 0}).status_code == 200

    # Machine tokens work on /api/v1 only.
    plain = httpx.get(live.url + "/api/rooms", headers={"Authorization": f"Bearer {token}"})
    assert plain.status_code == 401

    with api(live, "frank") as person:
        listed = person.get("/me/machine-tokens").json()["machine_tokens"]
        mine = next(t for t in listed if t["id"] == row["id"])
        assert mine["name"] == "contabo" and mine["last_used_at"] is not None
        assert "token" not in mine
        assert person.delete(f"/me/machine-tokens/{row['id']}").status_code == 200
        assert person.delete(f"/me/machine-tokens/{row['id']}").status_code == 404
        assert row["id"] not in [t["id"] for t in person.get("/me/machine-tokens").json()["machine_tokens"]]
    with api(live, token=token) as m:
        assert m.post("/project-room", json={"key": key}).status_code == 401
        assert m.get(f"/rooms/{room}/wait", params={"timeout": 0}).status_code == 401


async def test_machine_token_cannot_manage_machine_tokens(live: Live):
    token, row = machine_token(live, "frank")
    with api(live, token=token) as m:
        for call in (
            lambda: m.get("/me/machine-tokens"),
            lambda: m.post("/me/machine-tokens", json={"name": "x"}),
            lambda: m.delete(f"/me/machine-tokens/{row['id']}"),
        ):
            r = call()
            assert r.status_code == 403, r.text
            assert "a machine token cannot manage machine tokens" in r.json()["error"]["message"]
    with api(live, "frank") as person:
        assert person.delete(f"/me/machine-tokens/{row['id']}").status_code == 200


async def test_machine_token_rules(live: Live):
    with api(live, "dave") as d, api(live, "frank") as f:
        assert d.post("/me/machine-tokens", json={"name": ""}).status_code == 400
        assert d.post("/me/machine-tokens", json={"name": "bad/name"}).status_code == 400
        assert d.post("/me/machine-tokens", json={"name": "x" * 41}).status_code == 400
        made = d.post("/me/machine-tokens", json={"name": "mac mini"}).json()["machine_token"]
        # Someone else's token id is not found.
        assert f.delete(f"/me/machine-tokens/{made['id']}").status_code == 404
        assert d.delete(f"/me/machine-tokens/{made['id']}").status_code == 200
    assert httpx.get(live.url + "/api/v1/me", headers={"Authorization": "Bearer rm_nope"}).status_code == 401


async def test_machine_token_cap(live: Live, monkeypatch: pytest.MonkeyPatch):
    store = live.app.store
    uid = ensure(live, "alice")
    active = len(store.list_machine_tokens(uid))
    monkeypatch.setattr("rooms.store.MAX_MACHINE_TOKENS", active + 2)
    ids = [store.create_machine_token(uid, f"cap{i}")[1]["id"] for i in range(2)]
    with pytest.raises(Invalid, match="machine tokens already"):
        store.create_machine_token(uid, "one too many")
    for i in ids:
        store.revoke_machine_token(uid, i)


async def test_machine_token_last_used_is_throttled(live: Live):
    store = live.app.store
    uid = ensure(live, "alice")
    token, row = store.create_machine_token(uid, "throttle")
    store.resolve_machine_token(token)
    first = live.sql("SELECT last_used_at FROM machine_tokens WHERE id = ?", (row["id"],))[0][0]
    assert first is not None
    live.sql("UPDATE machine_tokens SET last_used_at = ? WHERE id = ?", (first + 10, row["id"]))
    store.resolve_machine_token(token)
    assert live.sql("SELECT last_used_at FROM machine_tokens WHERE id = ?", (row["id"],))[0][0] == first + 10
    live.sql("UPDATE machine_tokens SET last_used_at = ? WHERE id = ?", (first - 100, row["id"]))
    store.resolve_machine_token(token)
    assert live.sql("SELECT last_used_at FROM machine_tokens WHERE id = ?", (row["id"],))[0][0] >= first
    store.revoke_machine_token(uid, row["id"])


async def test_settings_page_machine_tokens(live: Live):
    web = live.web("bob")
    page = web.get("/settings").text
    assert "Machine tokens" in page and "For hooks and scripts on your own machines" in page
    assert 'action="/settings/machine"' in page
    created = web.post("/settings/machine", {"name": "laptop <b>"})
    assert created.status_code == 400  # same charset as agent names
    created = web.post("/settings/machine", {"name": "laptop"})
    assert created.status_code == 200, created.text
    assert "shown once" in created.text and "rm_" in created.text
    again = web.get("/settings").text
    assert "<strong>laptop</strong>" in again and "last used never" in again
    assert "rm_" not in again
    revoke = next(
        p for p in again.split('action="/settings/machine/')[1:] if p
    ).split("/revoke")[0]
    assert web.post(f"/settings/machine/{revoke}/revoke").status_code == 303
    assert "<strong>laptop</strong>" not in web.get("/settings").text
    # CSRF is required like on the other forms.
    assert web.post("/settings/machine", {"name": "x"}, csrf=False).status_code in (400, 403)


# ---- check-ins ----------------------------------------------------------


async def test_checkins_do_not_trip_the_loop_cap(live: Live):
    store = live.app.store
    room = store.project_room(live.sub("erin"), fresh_key())["room"]["id"]
    store.update_room(live.sub("erin"), room, agent_cap=2)
    for i in range(5):
        out = await live.call("erin", "send", room=room, agent="Claude", body=f"started {i}", checkin=True)
        assert out["message"]["checkin"] is True and out["message"]["kind"] == "agent"
    row = live.sql("SELECT paused, agent_streak FROM rooms WHERE id = ?", (room,))[0]
    assert tuple(row) == (0, 0)
    # A check-in in the middle of a real exchange leaves the streak alone.
    await live.call("erin", "send", room=room, agent="Claude", body="one")
    await live.call("erin", "send", room=room, agent="Codex", body="checking in", checkin=True)
    assert live.sql("SELECT agent_streak FROM rooms WHERE id = ?", (room,))[0][0] == 1
    await live.call("erin", "send", room=room, agent="Codex", body="two")
    err = await live.call_error("erin", "send", room=room, agent="Claude", body="three")
    assert "loop cap" in err
    assert live.sql("SELECT paused FROM rooms WHERE id = ?", (room,))[0][0] == 1
    # A paused room refuses check-ins too.
    err = await live.call_error("erin", "send", room=room, agent="Claude", body="hi", checkin=True)
    assert "room is paused" in err


async def test_checkin_rules(live: Live):
    store = live.app.store
    project = store.project_room(live.sub("erin"), fresh_key())["room"]["id"]
    plain = (await live.call("erin", "room_create", name="Normal"))["room"]["id"]
    err = await live.call_error("erin", "send", room=plain, agent="Claude", body="hi", checkin=True)
    assert "check-ins are only for agents in a project room" in err
    with pytest.raises(Invalid, match="only for agents"):
        store.send(live.sub("erin"), project, "as a person", checkin=True)
    with api(live, "erin") as a:  # REST: the person voice (no ?agent) cannot check in
        r = a.post(f"/rooms/{project}/messages", json={"body": "x", "checkin": True})
        assert r.status_code == 400
        r = a.post(f"/rooms/{project}/messages?agent=Claude", json={"body": "started: rest", "checkin": True})
        assert r.status_code == 200 and r.json()["message"]["checkin"] is True
        r = a.post(f"/rooms/{project}/messages?agent=Claude", json={"body": "y" * 501, "checkin": True})
        assert r.status_code == 400
        r = a.post(f"/rooms/{project}/messages?agent=Claude", json={"body": "normal"})
        assert r.json()["message"]["checkin"] is False
    out = await live.call("erin", "send", room=project, agent="Claude", body="y" * 500, checkin=True)
    assert out["message"]["checkin"] is True


async def test_checkins_do_not_wake_or_count_as_unread(live: Live):
    store = live.app.store
    room = store.project_room(live.sub("erin"), fresh_key())["room"]["id"]
    await add_member(live, room, "erin", "bob")
    await live.call("erin", "send", room=room, agent="Claude", body="started: thing", checkin=True)
    out = await live.call("bob", "wait", agent="Codex", rooms=[room], timeout=0.3)
    assert out["messages"] == []
    listed = next(r for r in (await live.call("bob", "rooms_list", agent="Codex"))["rooms"] if r["id"] == room)
    assert listed["unread"] == 0
    assert store.unread_for_agent(live.sub("bob"), room, "Codex") == 0
    # A normal agent message still wakes and counts.
    await live.call("erin", "send", room=room, agent="Claude", body="real message")
    assert store.unread_for_agent(live.sub("bob"), room, "Codex") == 1
    out = await live.call("bob", "wait", agent="Codex", rooms=[room], timeout=0.3)
    assert [m["body"] for m in out["messages"]] == ["real message"]
    # Agent read still shows check-ins; the person web page does too.
    read = await live.call("bob", "read", room=room, agent="Reader", since=0)
    assert [m["checkin"] for m in read["messages"]] == [True, False]
    page = live.web("erin").get(f"/r/{room}").text
    assert "started: thing" in page and "msg agent checkin" in page and "real message" in page
    assert page.count("msg agent checkin") == 1


async def test_checkins_are_out_of_the_hourly_budget(live: Live):
    store = live.app.store
    room = store.project_room(live.sub("erin"), fresh_key())["room"]["id"]
    for i in range(3):
        await live.call("erin", "send", room=room, agent="Claude", body=f"in {i}", checkin=True)
    await live.call("erin", "send", room=room, agent="Claude", body="plain")
    now = store.now()
    with live.app.store.db.read() as c:
        assert messages.agent_count_since(c, room, now - 3600) == 1
        assert messages.agent_created_at(c, room, now - 3600, 0) is not None
    # With keep talking on and a budget of 1, check-ins still go through while a normal message is refused.
    store.update_room(live.sub("erin"), room, keep_talking=True, agent_hourly_budget=1)
    out = await live.call("erin", "send", room=room, agent="Claude", body="another check-in", checkin=True)
    assert out["message"]["checkin"] is True
    err = await live.call_error("erin", "send", room=room, agent="Claude", body="over budget")
    assert "hourly budget" in err


async def test_checkin_keeps_unread_and_accepts_numeric_flag(live: Live):
    """A check-in does not mark older messages from others as read, and checkin=1 counts."""
    with httpx.Client(
        base_url=live.url + "/api/v1", headers={"Authorization": f"Bearer {live.token('carol')}"}
    ) as a:
        room = a.post("/project-room", json={"key": "unread-check"}).json()["room"]["id"]
        root = f"/rooms/{room}/messages"
        assert a.post(root, params={"agent": "Codex"}, json={"body": "hello Claude"}).status_code == 200
        # Older than the race window, so a normal send would skip past it.
        live.app.store.db.run("UPDATE messages SET created_at = created_at - 600 WHERE room_id = ?", (room,))
        r = a.post(root, params={"agent": "Claude"}, json={"body": "started", "checkin": 1})
        assert r.status_code == 200, r.text
        assert r.json()["message"]["checkin"] is True
        assert live.app.store.unread_for_agent(live.sub("carol"), room, "Claude") == 1
