"""Drive the real HTTP server with user and released agent tokens on /api/v1."""

from __future__ import annotations

import asyncio
import time

import httpx
import jwt
from conftest import Live, add_member, make_room
from test_agent_api import _signed_in_agent
from test_wake_and_auth import AUD, ISS, _jwt_setup


def api(live: Live, who: str = "carol") -> httpx.Client:
    return httpx.Client(
        base_url=live.url + "/api/v1",
        headers={"Authorization": f"Bearer {live.token(who)}"},
    )


async def test_room_lifecycle(live: Live):
    with api(live) as a, api(live, "dave") as b:
        r = a.post("/rooms", json={"name": "REST room"})
        assert r.status_code == 200, r.text
        room = r.json()["room"]["id"]
        root = f"/rooms/{room}"
        assert room in [item["id"] for item in a.get("/rooms").json()["rooms"]]
        assert b.get(root).status_code == 404
        assert b.get(root).json() == b.get("/rooms/missing").json()
        inv = a.post(root + "/invite", json={}).json()["invite"]
        assert b.post("/join", json={"invite": inv}).status_code == 200
        members = b.get(root + "/members").json()["members"]
        assert {m["id"] for m in members} == {live.sub("carol"), live.sub("dave")}
        assert b.post(root + "/settings", json={"agent_cap": 5}).status_code == 403
        assert (
            a.post(root + "/settings", json={"agent_cap": 5, "keep_talking": True}).status_code == 200
        )
        assert a.get(root + "/settings").json()["room"]["agent_cap"] == 5
        assert b.post(root + "/resume").status_code == 403
        assert a.post(root + "/resume").status_code == 200


async def test_messages_memory_status_tasks(live: Live):
    room = await make_room(live, "carol")
    with api(live) as a:
        root = f"/rooms/{room}"
        message = a.post(root + "/messages", json={"body": "Hello @Carol", "mentions": ["Carol"]}).json()[
            "message"
        ]
        assert message["kind"] == "human"
        mid = message["id"]
        reply = a.post(root + "/messages", json={"body": "Reply", "thread": mid})
        assert reply.status_code == 200, reply.text
        assert (
            len(a.get(root + "/messages", params={"since": 0, "thread": mid}).json()["messages"]) >= 1
        )
        assert a.post(root + "/read", json={"cursor": mid}).status_code == 200
        assert a.post(root + "/read", json={"cursor": 9999999}).status_code == 400
        assert a.get(root + "/unread").json()["unread"] == 0
        assert a.get(root + "/wait", params={"timeout": 0}).status_code == 200
        assert a.post(root + "/status?agent=Codex", json={"status": "needs_you"}).status_code == 200
        details = a.get(root).json()
        assert any(
            x["status"] == "needs_you" and "status_note" in x and "label" in x
            for x in details["agents"]
        )
        assert a.post(root + "/memory", json={"about": "API proof"}).status_code == 200
        assert a.get(root + "/memory?history=true").json()["memory"]["about"] == "API proof"
        assert "API proof" in a.get(root + "/memory?format=markdown").text
        task = a.post(root + "/tasks", json={"title": "Test API"}).json()["task"]["id"]
        assert a.get(root + "/tasks").status_code == 200
        for action, data in [
            ("claim", {}),
            ("renew", {}),
            ("release", {}),
            ("claim", {}),
            ("block", {"reason": "Waiting"}),
            ("claim", {}),
            ("done", {}),
        ]:
            r = a.post(root + f"/tasks/{task}/{action}", json=data)
            assert r.status_code == 200, r.text
        assert a.post(root + "/listen", json={}).status_code == 200
        assert a.post(root + "/messages", content="[]").status_code == 400


async def test_channel_bridge_agent_param_and_wait_since(live: Live):
    room = await make_room(live, "carol", "Bridge room")
    await add_member(live, room, "carol", "dave")
    with api(live, "carol") as a, api(live, "dave") as b:
        assert a.post(f"/rooms/{room}/settings", json={"agent_cap": 2}).status_code == 200
        # Person post does not count as agent
        p1 = a.post(f"/rooms/{room}/messages", json={"body": "hello from person"})
        assert p1.status_code == 200
        assert p1.json()["message"]["kind"] == "human"
        since = p1.json()["id"]

        # Agent posts via ?agent= count toward loop cap
        a1 = a.post(f"/rooms/{room}/messages?agent=HelperBot", json={"body": "agent 1"})
        assert a1.status_code == 200
        assert a1.json()["message"]["kind"] == "agent"
        a2 = b.post(f"/rooms/{room}/messages?agent=OtherBot", json={"body": "agent 2"})
        assert a2.status_code == 200
        assert a2.json()["room"]["paused"] is False
        a3 = a.post(f"/rooms/{room}/messages?agent=HelperBot", json={"body": "agent 3"})
        assert a3.status_code == 400
        assert a.get(f"/rooms/{room}").json()["room"]["paused"] is True

        # Wait with ?since= returns messages strictly after since immediately
        waited = b.get(f"/rooms/{room}/wait", params={"since": since, "timeout": 1})
        assert waited.status_code == 200
        ids = [m["id"] for m in waited.json()["messages"]]
        assert a1.json()["id"] in ids
        assert a2.json()["id"] in ids

        # Long-poll wait?since= wakes quickly when a new message arrives
        last_id = max(ids)
        async with httpx.AsyncClient(
            base_url=live.url + "/api/v1",
            headers={"Authorization": f"Bearer {live.token('dave')}"},
            timeout=15,
        ) as async_b:
            waiter = asyncio.create_task(
                async_b.get(f"/rooms/{room}/wait", params={"since": last_id, "timeout": 10})
            )
            await asyncio.sleep(0.2)
            p2 = a.post(f"/rooms/{room}/messages", json={"body": "wake bridge"})
            assert p2.status_code == 200
            t0 = time.monotonic()
            got = await waiter
            assert time.monotonic() - t0 < 2.0
            assert got.status_code == 200
            assert [m["id"] for m in got.json()["messages"]] == [p2.json()["id"]]


async def test_auth_and_agent_scope(live: Live):
    one = await make_room(live, "carol")
    two = await make_room(live, "carol")
    token = await _signed_in_agent(live, "carol", "carol", one, "API Scope")
    with httpx.Client(base_url=live.url) as c:
        for bad in ["", "bad", "ra_bad"]:
            r = c.get(
                "/api/v1/rooms",
                headers={"Authorization": f"Bearer {bad}"} if bad else {},
            )
            assert r.status_code == 401
            assert r.json()["error"]["code"] == "unauthorized"
            assert r.headers.get("www-authenticate") == "Bearer"
        c.headers["Authorization"] = f"Bearer {token}"
        assert [r["id"] for r in c.get("/api/v1/rooms").json()["rooms"]] == [one]
        for suffix in ["", "/messages", "/members", "/memory", "/tasks", "/unread"]:
            assert c.get(f"/api/v1/rooms/{two}{suffix}").status_code == 404
        for suffix in [
            "/messages",
            "/status",
            "/memory",
            "/invite",
            "/settings",
            "/resume",
            "/read",
            "/tasks",
            "/tasks/1/claim",
        ]:
            assert c.post(f"/api/v1/rooms/{two}{suffix}", json={}).status_code == 404
        assert c.post("/api/v1/rooms", json={"name": "No"}).status_code == 403
        assert c.post("/api/v1/join", json={"invite": "No"}).status_code == 403
        assert c.get(f"/api/rooms/{one}/messages").status_code == 200
        live.sql("UPDATE agent_tokens SET expires_at = 0 WHERE room_id = ?", (one,))
        assert c.get("/api/v1/rooms").status_code == 401
    async with httpx.AsyncClient() as client:
        schema = (await client.get(live.url + "/api/v1/openapi.json")).json()
    assert schema["openapi"] == "3.1.0"
    assert "/api/v1/rooms/{room_id}/tasks/{task_id}/{action}" in schema["paths"]


async def test_workos_jwt_over_rest(live: Live, monkeypatch):
    keys, _inner, verifier, calls = _jwt_setup()
    monkeypatch.setattr(live.app, "user_verifier", verifier)
    with httpx.Client(base_url=live.url + "/api/v1") as c:
        good = keys.create_token(subject="user_01", issuer=ISS, audience=AUD)
        c.headers["Authorization"] = f"Bearer {good}"
        r = c.post("/rooms", json={"name": "WorkOS token room"})
        assert r.status_code == 200, r.text
        room = r.json()["room"]["id"]
        assert c.get(f"/rooms/{room}").status_code == 200
        expired = jwt.encode(
            {"sub": "user_01", "iss": ISS, "aud": AUD, "exp": int(time.time()) - 3600},
            keys.private_key.get_secret_value(),
            algorithm="RS256",
        )
        for token in [
            expired,
            good[:-8] + "invalid!",
            keys.create_token(subject="user_01", issuer=ISS, audience="other"),
        ]:
            c.headers["Authorization"] = f"Bearer {token}"
            assert c.get("/rooms").status_code == 401
        assert len(calls) == 1


async def test_unread_and_cursor_scope(live: Live):
    one = await make_room(live, "carol")
    two = await make_room(live, "carol")
    await add_member(live, one, "carol", "dave")
    with api(live) as a, api(live, "dave") as b:
        first = a.post(f"/rooms/{one}/messages", json={"body": "For Dave"}).json()["id"]
        other = a.post(f"/rooms/{two}/messages", json={"body": "Private"}).json()["id"]
        assert {one, two} <= {r["id"] for r in a.get("/rooms").json()["rooms"]}
        assert b.get(f"/rooms/{one}/unread").json()["unread"] == 1
        assert b.post(f"/rooms/{one}/read", json={"cursor": other}).status_code == 400
        assert b.post(f"/rooms/{one}/read", json={"cursor": first}).status_code == 200
        assert b.post(f"/rooms/{one}/read", json={"cursor": 0}).status_code == 200
        assert b.get(f"/rooms/{one}/unread").json()["unread"] == 0
