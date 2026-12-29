"""Shared rooms on /api/v1: aliases and IDs, members, bots, files and once-only sends."""

from __future__ import annotations

import asyncio
import os
import shutil
import sqlite3
import time
from pathlib import Path

import httpx
import jwt
import pytest
from conftest import USERS, Live, _free_port, add_member, make_room, run_live
from fastmcp.server.auth.providers.jwt import RSAKeyPair
from test_agent_api import _approve, _invite, _poll, _signed_in_agent, _since_last_poll, _start

from rooms import auth, files
from rooms.config import Settings
from rooms.db import SCHEMA, Database
from rooms.store import DEFAULT_LIMITS, Store


@pytest.fixture
def server(tmp_path: Path):
    port = _free_port()
    settings = Settings(
        auth_mode="dev",
        base_url=f"http://127.0.0.1:{port}",
        db_path=str(tmp_path / "rooms.db"),
        dev_tokens={tok: user for tok, user in USERS.values()},
        cookie_secure=False,
        log_level="WARNING",
    )
    with run_live(settings, port) as live:
        yield live


def api(live: Live, who: str) -> httpx.Client:
    headers = {"Authorization": f"Bearer {live.token(who)}"}
    assert httpx.get(live.url + "/api/v1/me", headers=headers).status_code == 200
    return httpx.Client(base_url=live.url + "/api/v1", headers=headers, timeout=30)


def wait_async(live: Live, who: str, path: str) -> asyncio.Task:
    async def go() -> httpx.Response:
        async with httpx.AsyncClient(timeout=40) as client:
            return await client.get(
                live.url + "/api/v1" + path, headers={"Authorization": f"Bearer {live.token(who)}"}
            )

    return asyncio.create_task(go())


def upload(client: httpx.Client, room: str, data: bytes = b"hello", name: str = "a.txt", mime: str = "text/plain"):
    return client.post(f"/rooms/{room}/files", params={"name": name, "mime": mime}, content=data)


def events(client: httpx.Client, room: str) -> list[tuple[str, str]]:
    msgs = client.get(f"/rooms/{room}/messages", params={"since": 0}).json()["messages"]
    return [(m["event"]["type"], m["event"]["user"]["name"]) for m in msgs if m["event"]]


def test_me_features_code_and_handle_rules(server: Live):
    with api(server, "alice") as a, api(server, "bob") as b:
        me = a.get("/me").json()
        assert me["features"] == ["handles", "members", "bots", "files", "once"]
        code = me["user"]["code"]
        assert len(code) == 9 and code[4] == "-" and not set(code.replace("-", "")) & set("ILOU")
        assert me["user"]["handle"] is None
        assert a.get("/me").json()["user"]["code"] == code  # stable
        assert b.get("/me").json()["user"]["code"] != code

        for bad in ["ab", "a" * 25, "_abc", "a b c", "añá", "", None, 7]:
            assert a.post("/me/handle", json={"handle": bad}).status_code == 400, bad
        r = a.post("/me/handle", json={"handle": "@Alice_1"})
        assert r.json()["user"]["handle"] == "alice_1" and r.json()["user"]["code"] == code
        assert b.post("/me/handle", json={"handle": "ALICE_1"}).status_code == 409
        assert b.post("/me/handle", json={"handle": "Admin"}).status_code == 409

        # The old alias stays held for its owner, who may take it back.
        assert a.post("/me/handle", json={"handle": "alice_2"}).status_code == 200
        assert b.post("/me/handle", json={"handle": "alice_1"}).status_code == 409
        assert b.post("/contacts", json={"handle": "alice_1"}).status_code == 404
        assert a.post("/me/handle", json={"handle": "alice_1"}).status_code == 200
        assert b.post("/me/handle", json={"handle": "alice_2"}).status_code == 409
        server.sql("UPDATE handle_holds SET held_until = 1")
        assert b.post("/me/handle", json={"handle": "alice_2"}).status_code == 200


def test_handle_changes_are_limited_to_five_a_day(server: Live):
    server.app.store.limits = dict(DEFAULT_LIMITS)
    with api(server, "alice") as a, api(server, "bob") as b:
        assert b.post("/me/handle", json={"handle": "taken"}).status_code == 200
        for i in range(5):
            assert a.post("/me/handle", json={"handle": f"name{i}"}).status_code == 200
        assert a.post("/me/handle", json={"handle": "name4"}).status_code == 200  # no change
        assert a.post("/me/handle", json={"handle": "name9"}).status_code == 429
        # Asking about aliases is limited too, taken ones included.
        codes = [a.post("/me/handle", json={"handle": "taken"}).status_code for _ in range(20)]
        assert codes[0] == 409 and codes[-1] == 429


def test_contacts_by_handle_and_code_hide_the_email(server: Live):
    with api(server, "alice") as a, api(server, "bob") as b, api(server, "carol") as c:
        b.post("/me/handle", json={"handle": "bobby"})
        code = c.get("/me").json()["user"]["code"]

        by_handle = a.post("/contacts", json={"handle": "@BOBBY"}).json()["contact"]
        assert by_handle["id"] == server.sub("bob")
        assert by_handle["email"] is None and by_handle["handle"] == "bobby"
        by_code = a.post("/contacts", json={"code": code.lower().replace("-", " ")}).json()["contact"]
        assert by_code["id"] == server.sub("carol") and by_code["email"] is None

        listed = a.get("/contacts").json()["contacts"]
        assert [x["email"] for x in listed] == [None, None]
        assert a.get("/contacts", params={"q": "example.com"}).json()["contacts"] == []
        assert len(a.get("/contacts", params={"q": "bob"}).json()["contacts"]) == 1

        # A direct invite works and shows no email anywhere until they share a room.
        room = a.post("/rooms", json={"name": "Hidden"}).json()["room"]["id"]
        sent = a.post(f"/rooms/{room}/invites/user", json={"user_id": server.sub("bob")})
        assert sent.status_code == 200 and "bob@example.com" not in sent.text
        assert "bob@example.com" not in a.get(f"/rooms/{room}/invites").text
        assert b.post(f"/invites/{sent.json()['invite']['id']}/accept").status_code == 200
        shared = {x["id"]: x["email"] for x in a.get("/contacts").json()["contacts"]}
        assert shared[server.sub("bob")] == "bob@example.com" and shared[server.sub("carol")] is None

        # Knowing the email and adding it shows it.
        again = a.post("/contacts", json={"email": "carol@example.com"}).json()["contact"]
        assert again["email"] == "carol@example.com"
        assert a.post("/contacts", json={"code": code}).json()["contact"]["email"] == "carol@example.com"

        for body in [{}, {"email": "a@example.com", "handle": "bobby"}, {"handle": 5}, {"code": "short"}]:
            assert a.post("/contacts", json=body).status_code == 400, body
        missing = [
            a.post("/contacts", json=body)
            for body in [{"handle": "nobody"}, {"code": "0000-0000"}, {"email": "no@example.com"}]
        ]
        assert {r.status_code for r in missing} == {404}
        assert len({r.text for r in missing}) == 1


def test_contact_rate_limit_counts_every_way_before_the_lookup(server: Live):
    server.app.store.limits = dict(DEFAULT_LIMITS)
    with api(server, "alice") as a, api(server, "bob") as b:
        b.post("/me/handle", json={"handle": "bobby"})
        for i in range(20):
            body = [{"handle": "nobody"}, {"code": "00000000"}, {"email": "x@example.com"}][i % 3]
            assert a.post("/contacts", json=body).status_code == 404
        assert a.post("/contacts", json={"handle": "bobby"}).status_code == 429
        assert a.post("/contacts", json={"code": "00000000"}).status_code == 429


async def test_members_invites_and_link_revoke(server: Live):
    with api(server, "alice") as a, api(server, "bob") as b, api(server, "carol") as c:
        room = a.post("/rooms", json={"name": "People"}).json()["room"]["id"]
        root = f"/rooms/{room}"
        link = a.post(root + "/invite", json={"uses": 5}).json()["invite"]
        assert b.post("/join", json={"invite": link}).status_code == 200
        a.post("/contacts", json={"email": "carol@example.com"})
        invite = a.post(root + "/invites/user", json={"user_id": server.sub("carol")}).json()["invite"]

        members = {m["id"]: m for m in b.get(root).json()["members"]}
        bob = members[server.sub("bob")]
        assert len(bob["tag"]) == 4 and bob["joined_at"].endswith("Z") and bob["bots"] == []
        assert bob["online"] is False and bob["role"] == "member"
        assert b.get(root + "/wait", params={"timeout": 0, "since": 0}).status_code == 200
        assert {m["id"]: m["online"] for m in a.get(root + "/members").json()["members"]} == {
            server.sub("alice"): False,
            server.sub("bob"): True,
        }
        server.sql("UPDATE members SET last_wait_at = last_wait_at - 121")
        assert not any(m["online"] for m in a.get(root).json()["members"])
        await server.call("bob", "wait", agent="Claude", rooms=[room], timeout=5)
        assert {m["id"]: m["online"] for m in a.get(root).json()["members"]}[server.sub("bob")]

        listed = a.get(root + "/invites").json()
        assert [i["id"] for i in listed["invites"]] == [invite["id"]]
        assert listed["invites"][0]["invitee"]["name"] == "Carol"
        assert listed["links"][0]["uses"] == 1 and listed["links"][0]["max_uses"] == 5
        link_id = listed["links"][0]["id"]
        assert b.get(root + "/invites").status_code == 403
        assert b.post(f"{root}/invites/link/{link_id}/revoke").status_code == 403
        assert c.get(root + "/invites").status_code == 404
        assert a.post(f"{root}/invites/link/999999/revoke").status_code == 404
        assert a.post(f"{root}/invites/link/{link_id}/revoke").json() == {"revoked": True}
        assert c.post("/join", json={"invite": link}).status_code == 400
        assert a.get(root + "/invites").json()["links"] == []
        assert c.post(f"/invites/{invite['id']}/accept").status_code == 200
        assert a.get(root + "/invites").json()["invites"] == []
        assert events(a, room) == [("joined", "Bob"), ("joined", "Carol")]


async def test_remove_ends_the_wait_blocks_everything_and_needs_a_new_invite(server: Live):
    with api(server, "alice") as a, api(server, "bob") as b:
        room = a.post("/rooms", json={"name": "Out"}).json()["room"]["id"]
        root = f"/rooms/{room}"
        link = a.post(root + "/invite", json={"uses": 5}).json()["invite"]
        assert b.post("/join", json={"invite": link}).status_code == 200
        token = await _signed_in_agent(server, "alice", "bob", room, "Robot")
        ra = {"Authorization": f"Bearer {token}"}
        listen = httpx.post(f"{server.url}/api/rooms/{room}/listen", headers=ra).json()["command"]
        listen_token = "rl_" + listen.split("rl_", 1)[1].split("'")[0]
        fid = upload(a, room).json()["file"]["id"]
        a.post(root + "/messages", json={"body": "see", "files": [fid]})
        b.post(root + "/bots", json={"bots": [{"name": "Helper", "open": True}]})
        assert b.get(f"{root}/files/{fid}").status_code == 200
        last = a.get(root + "/messages", params={"since": 0}).json()["messages"][-1]["id"]

        person_wait = wait_async(server, "bob", f"{root}/wait?since={last}&timeout=30")
        agent_wait = wait_async(server, "bob", f"{root}/wait?agent=Bot&timeout=30")
        mcp_wait = asyncio.create_task(server.call("bob", "wait", agent="Other", rooms=[room], timeout=30))
        await asyncio.sleep(1)
        # The agent waits returned the history at once; wait again with nothing new.
        await agent_wait
        await mcp_wait
        agent_wait = wait_async(server, "bob", f"{root}/wait?agent=Bot&timeout=30")
        mcp_wait = asyncio.create_task(server.call("bob", "wait", agent="Other", timeout=30))
        await asyncio.sleep(1)
        assert not person_wait.done() and not agent_wait.done() and not mcp_wait.done()

        assert b.post(f"{root}/members/{server.sub('alice')}/remove").status_code == 403
        assert a.post(f"{root}/members/{server.sub('alice')}/remove").status_code == 400
        assert a.post(f"{root}/members/{server.sub('carol')}/remove").status_code == 404
        started = time.monotonic()
        assert a.post(f"{root}/members/{server.sub('bob')}/remove").json() == {"removed": True}
        assert (await person_wait).status_code == 404
        assert (await agent_wait).status_code == 404
        await mcp_wait
        assert time.monotonic() - started < 5

        for r in [
            b.get(root),
            b.get(root + "/messages"),
            b.get(root + "/wait", params={"timeout": 0}),
            b.post(root + "/messages", json={"body": "x"}),
            b.get(f"{root}/files/{fid}"),
            upload(b, room),
            b.post(root + "/bots", json={"bots": []}),
            b.post(root + "/leave"),
        ]:
            assert r.status_code == 404, r.request.url
        assert httpx.get(f"{server.url}/api/rooms/{room}/messages", headers=ra).status_code == 401
        headers = {"Authorization": f"Bearer {listen_token}"}
        assert httpx.get(f"{server.url}/api/listen?timeout=0", headers=headers).status_code == 401
        assert server.sql("SELECT COUNT(*) FROM room_bots")[0][0] == 0
        assert events(a, room)[-1] == ("removed", "Bob")

        # The old link is dead; a new invitation brings them back, the old agent token does not.
        assert b.post("/join", json={"invite": link}).status_code == 400
        fresh = a.post(root + "/invite", json={}).json()["invite"]
        assert b.post("/join", json={"invite": fresh}).status_code == 200
        assert httpx.get(f"{server.url}/api/rooms/{room}/messages", headers=ra).status_code == 401


def test_leave_as_member_owner_and_last_person(server: Live):
    with api(server, "alice") as a, api(server, "bob") as b, api(server, "carol") as c:
        room = a.post("/rooms", json={"name": "Going"}).json()["room"]["id"]
        root = f"/rooms/{room}"
        link = a.post(root + "/invite", json={"uses": 5}).json()["invite"]
        b.post("/join", json={"invite": link})
        c.post("/join", json={"invite": link})
        server.sql("UPDATE members SET joined_at = 10 WHERE user_id = ?", (server.sub("carol"),))
        fid = upload(a, room).json()["file"]["id"]
        path = server.app.store.folder.path(fid)

        assert b.post(root + "/leave").json() == {"left": True, "deleted": False, "owner": None}
        assert b.get(root).status_code == 404 and b.post(root + "/leave").status_code == 404

        out = a.post(root + "/leave").json()
        assert out["deleted"] is False and out["owner"]["id"] == server.sub("carol")
        assert c.get(root).json()["room"]["role"] == "owner"
        assert events(c, room)[-3:] == [("left", "Bob"), ("left", "Alice"), ("owner-changed", "Carol")]
        assert path.is_file()

        assert c.post(root + "/leave").json() == {"left": True, "deleted": True, "owner": None}
        assert c.get(root).status_code == 404 and not path.exists()
        for table in ("rooms", "messages", "members", "files", "invites"):
            column = "id" if table == "rooms" else "room_id"
            assert server.sql(f"SELECT COUNT(*) FROM {table} WHERE {column} = ?", (room,))[0][0] == 0


def test_pause_rename_and_web_owner_still_cannot_leave(server: Live):
    with api(server, "alice") as a, api(server, "bob") as b:
        room = a.post("/rooms", json={"name": "Old name"}).json()["room"]["id"]
        root = f"/rooms/{room}"
        b.post("/join", json={"invite": a.post(root + "/invite", json={}).json()["invite"]})
        assert b.post(root + "/pause").status_code == 403
        out = a.post(root + "/pause").json()["room"]
        assert out["paused"] is True and out["paused_reason"] == "paused by Alice"
        assert a.post(root + "/resume").json()["room"]["paused"] is False

        assert b.post(root + "/settings", json={"name": "Mine"}).status_code == 403
        assert a.post(root + "/settings", json={"name": "  "}).status_code == 400
        assert a.post(root + "/settings", json={"name": 4}).status_code == 400
        assert a.post(root + "/settings", json={"name": " New   name "}).json()["room"]["name"] == "New name"
        a.post(root + "/settings", json={"name": "New name"})  # no change, no message
        assert events(b, room) == [
            ("joined", "Bob"),
            ("paused", "Alice"),
            ("resumed", "Alice"),
            ("renamed", "Alice"),
        ]
        assert server.web("alice").post(f"/r/{room}/leave").status_code == 400


async def test_pause_and_resume_wake_a_waiting_member(server: Live):
    with api(server, "alice") as a, api(server, "bob") as b:
        room = a.post("/rooms", json={"name": "Stop"}).json()["room"]["id"]
        root = f"/rooms/{room}"
        b.post("/join", json={"invite": a.post(root + "/invite", json={}).json()["invite"]})
        for action, paused, kind in [("pause", True, "paused"), ("resume", False, "resumed")]:
            since = b.get(root + "/messages", params={"since": 0}).json()["messages"][-1]["id"]
            waiting = wait_async(server, "bob", f"{root}/wait?since={since}&timeout=20")
            await asyncio.sleep(0.5)
            a.post(f"{root}/{action}")
            woke = (await asyncio.wait_for(waiting, 5)).json()
            assert woke["room"]["paused"] is paused
            assert [m["event"]["type"] for m in woke["messages"]] == [kind]
            a.post(f"{root}/{action}")  # no change, no message
            assert [t for t, _ in events(b, room)].count(kind) == 1


async def test_messages_carry_author_id_agent_and_event(server: Live):
    with api(server, "alice") as a:
        room = a.post("/rooms", json={"name": "Fields"}).json()["room"]["id"]
        mine = a.post(f"/rooms/{room}/messages", json={"body": "hi @Bob"}).json()["message"]
        assert mine["author_id"] == server.sub("alice") and mine["mentions"] == ["Bob"]
        assert mine["agent"] is None and mine["event"] is None and mine["files"] == []
        bot = a.post(f"/rooms/{room}/messages?agent=Helper", json={"body": "yo"}).json()["message"]
        assert bot["agent"] == "Helper" and bot["author_id"] == server.sub("alice")
        read = await server.call("alice", "read", room=room, agent="Claude", since=0)
        assert [m["agent"] for m in read["messages"]] == [None, "Helper"]


async def test_bots_list_and_wake_only_on_change(server: Live):
    with api(server, "alice") as a, api(server, "bob") as b:
        room = a.post("/rooms", json={"name": "Bots"}).json()["room"]["id"]
        root = f"/rooms/{room}"
        b.post("/join", json={"invite": a.post(root + "/invite", json={}).json()["invite"]})
        await server.call("alice", "read", room=room, agent="Claude")
        bots = [{"name": "Scout", "open": True}, {"name": "Scribe", "open": False}]
        waiting = asyncio.create_task(
            server.call("alice", "wait", agent="Claude", rooms=[room], timeout=20)
        )
        await asyncio.sleep(0.5)
        assert b.post(root + "/bots", json={"bots": bots}).json() == {"bots": bots, "changed": True}
        woke = await waiting
        assert [m["event"]["type"] for m in woke["messages"]] == ["bots"]
        assert woke["messages"][0]["kind"] == "system"

        members = {m["id"]: m for m in a.get(root).json()["members"]}
        assert members[server.sub("bob")]["bots"] == bots and members[server.sub("alice")]["bots"] == []
        assert b.post(root + "/bots", json={"bots": bots[::-1]}).json()["changed"] is False
        assert (await server.call("alice", "wait", agent="Claude", rooms=[room], timeout=0))["messages"] == []

        # Only the caller's own list is replaced.
        a.post(root + "/bots", json={"bots": [{"name": "Scout"}]})
        b.post(root + "/bots", json={"bots": []})
        members = {m["id"]: m["bots"] for m in a.get(root).json()["members"]}
        assert members == {server.sub("bob"): [], server.sub("alice"): [{"name": "Scout", "open": False}]}

        for bad in [
            None,
            "x",
            [{}],
            [{"name": " "}],
            [{"name": "a" * 61}],
            [{"name": "A"}, {"name": "a"}],
            [{"name": "A", "open": "yes"}],
            [{"name": f"b{i}"} for i in range(25)],
        ]:
            assert a.post(root + "/bots", json={"bots": bad}).status_code == 400, bad


def test_bot_look_is_kept_shown_and_checked(server: Live):
    with api(server, "alice") as a:
        root = f"/rooms/{a.post('/rooms', json={'name': 'Looks'}).json()['room']['id']}"
        bots = [{"name": "Ledger", "open": True, "look": "agent-1;320;#ff66aa"}]
        assert a.post(root + "/bots", json={"bots": bots}).json() == {"bots": bots, "changed": True}
        assert a.get(root).json()["members"][0]["bots"] == bots
        assert a.post(root + "/bots", json={"bots": bots}).json()["changed"] is False
        other = [{**bots[0], "look": "x" * 120}]
        assert a.post(root + "/bots", json={"bots": other}).json()["changed"] is True
        for bad in ["", "x" * 121, "a b", "a\n", "é", 1]:
            body = {"bots": [{"name": "Ledger", "look": bad}]}
            assert a.post(root + "/bots", json=body).status_code == 400, bad


def test_file_upload_download_and_who_may_name_it(server: Live):
    with api(server, "alice") as a, api(server, "bob") as b, api(server, "carol") as c:
        room = a.post("/rooms", json={"name": "Files"}).json()["room"]["id"]
        other = a.post("/rooms", json={"name": "Other"}).json()["room"]["id"]
        root = f"/rooms/{room}"
        b.post("/join", json={"invite": a.post(root + "/invite", json={}).json()["invite"]})

        r = upload(a, room, b"abc", '../../etc/"pass\r\nwd é.html', "text/html")
        file = r.json()["file"]
        assert file == {"id": file["id"], "name": "'pass" + "wd é.html", "mime": "text/html", "size": 3}
        assert server.app.store.folder.path(file["id"]).read_bytes() == b"abc"
        assert upload(a, room, mime="nonsense\r\nX: y").json()["file"]["mime"] == "application/octet-stream"

        url = f"{root}/files/{file['id']}"
        assert a.get(url).content == b"abc"
        assert b.get(url).status_code == 404  # not named by a message yet
        assert b.post(root + "/messages", json={"body": "x", "files": [file["id"]]}).status_code == 404
        assert a.post(f"/rooms/{other}/messages", json={"body": "x", "files": [file["id"]]}).status_code == 404
        sent = a.post(root + "/messages", json={"body": "", "files": [file["id"]]}).json()["message"]
        assert sent["files"] == [file] and sent["body"] == ""
        assert a.post(root + "/messages", json={"body": "again", "files": [file["id"]]}).status_code == 404

        got = b.get(url)
        assert got.content == b"abc" and got.headers["content-type"] == "text/html"
        assert got.headers["content-disposition"].startswith("attachment")
        assert got.headers["x-content-type-options"] == "nosniff"
        assert got.headers["cache-control"] == "private, no-store"
        assert c.get(url).status_code == 404
        assert c.get(url).text == c.get("/rooms/missing/files/x").text  # like a missing room
        assert upload(c, room).status_code == 404
        assert b.get(f"/rooms/{other}/files/{file['id']}").status_code == 404
        assert a.get(f"/rooms/{other}/files/{file['id']}").status_code == 404

        two = [upload(a, room, name=f"{i}.txt").json()["file"]["id"] for i in range(2)][::-1]
        msg = a.post(root + "/messages", json={"body": "two", "files": two}).json()["message"]
        assert [f["id"] for f in msg["files"]] == two  # the order they were named in
        many = [upload(a, room).json()["file"]["id"] for _ in range(11)]
        for bad in [many, [many[0], many[0]], "x", [1]]:
            assert a.post(root + "/messages", json={"body": "x", "files": bad}).status_code == 400
        assert a.post(root + "/messages", json={"body": " "}).status_code == 400


def test_file_limits(server: Live):
    store = server.app.store
    with api(server, "alice") as a:
        room = a.post("/rooms", json={"name": "Big"}).json()["room"]["id"]
        store.file_max_bytes = 1000
        assert upload(a, room, b"x" * 1000).status_code == 200
        r = upload(a, room, b"x" * 1001)
        assert r.status_code == 413 and r.json()["error"]["code"] == "too_large"

        def chunks():
            for _ in range(5):
                yield b"x" * 300

        assert upload(a, room, chunks()).status_code == 413  # no Content-Length
        assert upload(a, room, b"").status_code == 400
        assert list(store.folder.directory.glob("*.part")) == []

        store.room_files_max_bytes = 1500
        assert upload(a, room, b"x" * 600).status_code == 413
        assert upload(a, room, chunks()).status_code == 413
        assert upload(a, room, b"x" * 500).status_code == 200

        store.room_files_max_bytes = 10**9
        store.limits = dict(DEFAULT_LIMITS, file_upload=(3, 3600))
        nxt = a.post("/rooms", json={"name": "Next"}).json()["room"]["id"]
        assert [upload(a, nxt).status_code for _ in range(4)] == [200, 200, 200, 429]
        # The count is per room.
        last = a.post("/rooms", json={"name": "Last"}).json()["room"]["id"]
        assert upload(a, last).status_code == 200


def test_files_are_purged_with_messages_and_when_unnamed(server: Live):
    store = server.app.store
    with api(server, "alice") as a:
        room = a.post("/rooms", json={"name": "Purge"}).json()["room"]["id"]
        root = f"/rooms/{room}"
        old, unnamed, fresh, kept = [upload(a, room).json()["file"]["id"] for _ in range(4)]
        mid = a.post(root + "/messages", json={"body": "old", "files": [old]}).json()["message"]["id"]
        a.post(root + "/messages", json={"body": "new", "files": [kept]})
        server.sql("UPDATE messages SET created_at = 1 WHERE id = ?", (mid,))
        server.sql("UPDATE files SET created_at = created_at - 90000 WHERE id IN (?, ?)", (unnamed, kept))
        stray = store.folder.directory / "f_stray"
        stray.write_bytes(b"x")
        os.utime(stray, (1, 1))
        store.purge_expired()
        assert [store.folder.path(f).exists() for f in (old, unnamed, fresh, kept)] == [False, False, True, True]
        assert not stray.exists()
        assert a.get(f"{root}/files/{old}").status_code == 404
        assert a.get(f"{root}/files/{kept}").status_code == 200


def test_send_once_by_key(server: Live):
    store = server.app.store
    with api(server, "alice") as a, api(server, "bob") as b:
        room = a.post("/rooms", json={"name": "Once"}).json()["room"]["id"]
        other = a.post("/rooms", json={"name": "Once more"}).json()["room"]["id"]
        root = f"/rooms/{room}"
        b.post("/join", json={"invite": a.post(root + "/invite", json={}).json()["invite"]})
        fid = upload(a, room).json()["file"]["id"]
        first = a.post(root + "/messages", json={"body": "one", "key": "k1", "files": [fid]}).json()["message"]
        store.limits = dict(store.limits, send=(0, 60))  # a retry costs nothing
        again = a.post(root + "/messages", json={"body": "changed", "key": "k1", "files": [fid]})
        assert again.status_code == 200 and again.json()["message"] == first
        store.limits = dict(store.limits, send=(100, 60))
        ids = [
            client.post(path, json={"body": "one", "key": "k1"}).json()["message"]["id"]
            for client, path in [
                (b, root + "/messages"),
                (a, root + "/messages?agent=Helper"),
                (a, f"/rooms/{other}/messages"),
            ]
        ]
        assert len({first["id"], *ids}) == 4
        for bad in ["", "x" * 81, 3]:
            assert a.post(root + "/messages", json={"body": "x", "key": bad}).status_code == 400
        assert a.post(root + "/messages", json={"body": "x", "key": "x" * 80}).status_code == 200


def test_integration_token_reaches_the_new_paths_and_no_others(tmp_path, monkeypatch):
    keys = RSAKeyPair.generate()
    monkeypatch.setattr(auth, "legacy_user_verifier", lambda _: _Nobody())
    port = _free_port()
    settings = Settings(
        base_url=f"http://127.0.0.1:{port}",
        authkit_domain="https://example.authkit.app",
        db_path=str(tmp_path / "rooms.db"),
        pokebots_integration_public_key=keys.public_key,
    )
    now = int(time.time())
    token = jwt.encode(
        {
            "iss": "urn:pokebots:integrations",
            "aud": "rooms",
            "sub": "pokebots:ana",
            "iat": now,
            "exp": now + 120,
            "scope": "integration:use",
            "name": "Ana",
        },
        keys.private_key.get_secret_value(),
        algorithm="RS256",
    )
    with run_live(settings, port) as live:
        with httpx.Client(
            base_url=live.url + "/api/v1", headers={"Authorization": f"Bearer {token}"}
        ) as rest:
            room = rest.post("/rooms", json={"name": "Integration"}).json()["room"]["id"]
            root = f"/rooms/{room}"
            live.sql("DELETE FROM agents")  # making a room made the default identity
            assert rest.get("/me").json()["features"]
            assert rest.post("/me/handle", json={"handle": "ana"}).status_code == 200
            assert rest.get(root + "/invites").status_code == 200
            assert rest.post(root + "/bots", json={"bots": []}).status_code == 200
            assert rest.post(root + "/pause").status_code == 200
            fid = upload(rest, room).json()["file"]["id"]
            assert rest.get(f"{root}/files/{fid}").status_code == 200
            assert rest.post(root + "/invites/link/1/revoke").status_code == 404
            assert rest.post(root + "/members/someone/remove").status_code == 404
            assert rest.post(root + "/leave").status_code == 200
            # None of them made an agent identity.
            assert live.sql("SELECT name FROM agents WHERE user_id = 'pokebots:ana'") == []
            for method, path in [
                ("POST", root + "/invites"),
                ("GET", root + "/leave"),
                ("GET", root + "/bots"),
                ("DELETE", root + "/files/x"),
                ("GET", "/me/handle"),
            ]:
                assert rest.request(method, path).status_code in (404, 405), (method, path)
            assert rest.get(root + "/invites", headers={"Authorization": "Bearer nope"}).status_code == 401


class _Nobody:
    async def verify_token(self, token: str):
        return None


async def test_agent_tokens_cannot_use_the_new_routes(server: Live):
    room = await make_room(server, "alice", "Agents out")
    token = await _signed_in_agent(server, "alice", "bob", room)
    headers = {"Authorization": f"Bearer {token}"}
    root = f"{server.url}/api/v1/rooms/{room}"
    assert httpx.post(
        root + "/messages", headers=headers, json={"body": "hi", "bot_id": "a"}
    ).status_code == 403
    for method, path in [
        ("GET", "/invites"),
        ("POST", "/invites/link/1/revoke"),
        ("POST", "/members/x/remove"),
        ("POST", "/leave"),
        ("POST", "/pause"),
        ("POST", "/bots"),
        ("POST", "/files"),
        ("GET", "/files/x"),
    ]:
        assert httpx.request(method, root + path, headers=headers).status_code == 403, path
    assert httpx.post(f"{server.url}/api/v1/me/handle", headers=headers, json={}).status_code == 403


def test_openapi_lists_the_new_routes(server: Live):
    paths = httpx.get(server.url + "/api/v1/openapi.json").json()["paths"]
    for path, method in [
        ("/api/v1/me/handle", "post"),
        ("/api/v1/rooms/{room_id}/invites", "get"),
        ("/api/v1/rooms/{room_id}/invites/link/{invite_id}/revoke", "post"),
        ("/api/v1/rooms/{room_id}/members/{member_id}/remove", "post"),
        ("/api/v1/rooms/{room_id}/leave", "post"),
        ("/api/v1/rooms/{room_id}/pause", "post"),
        ("/api/v1/rooms/{room_id}/bots", "post"),
        ("/api/v1/rooms/{room_id}/files", "post"),
        ("/api/v1/rooms/{room_id}/files/{file_id}", "get"),
    ]:
        assert method in paths[path]


def test_current_database_migrates_in_place(tmp_path):
    """A database with today's tables (none of the new columns) opens and works."""
    path = str(tmp_path / "old.db")
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA.split("-- An alias a person gave up")[0])
    # The columns the running service added after those tables first shipped.
    conn.executescript(
        "ALTER TABLE rooms ADD COLUMN project_key TEXT;"
        "ALTER TABLE messages ADD COLUMN checkin INTEGER NOT NULL DEFAULT 0;"
    )
    conn.executescript(
        """
        INSERT INTO users (id, email, name, created_at) VALUES
          ('u_ana', 'ana@example.com', 'Ana', 1), ('u_ben', 'ben@example.com', 'Ben', 1);
        INSERT INTO rooms (id, name, owner_id, created_at) VALUES ('r_old', 'Old', 'u_ana', 1);
        INSERT INTO members (room_id, user_id, role, joined_at) VALUES ('r_old', 'u_ana', 'owner', 1);
        INSERT INTO messages (room_id, author_user_id, body, created_at) VALUES ('r_old', 'u_ana', 'old', 1);
        INSERT INTO contacts (user_id, contact_user_id, created_at) VALUES ('u_ana', 'u_ben', 1);
        """
    )
    conn.commit()
    conn.close()

    store = Store(Database(path))
    assert store.profile("u_ana")["code"]
    store.set_handle("u_ana", "ana")
    [message] = store.read_for_person("u_ana", "r_old", since=0)
    assert message["files"] == [] and message["event"] is None and message["author_id"] == "u_ana"
    [contact] = store.list_contacts("u_ana")
    assert contact["email"] == "ben@example.com"  # added by email before 'via' existed
    assert store.members("u_ana", "r_old")[0]["bots"] == []
    store.send("u_ana", "r_old", "again", key="k")
    Database(path)  # opening it a second time changes nothing


async def test_leaving_ends_agent_tokens_and_uncollected_sign_ins(server: Live):
    with api(server, "alice") as a, api(server, "bob") as b:
        room = a.post("/rooms", json={"name": "Bye"}).json()["room"]["id"]
        root = f"/rooms/{room}"
        link = a.post(root + "/invite", json={"uses": 5}).json()["invite"]
        assert b.post("/join", json={"invite": link}).status_code == 200
        token = await _signed_in_agent(server, "alice", "bob", room, "Robot")
        ra = {"Authorization": f"Bearer {token}"}
        started = _start(server, await _invite(server, room, "alice"), "Late").json()
        assert _approve(server, "bob", started["user_code"]).status_code == 200

        assert b.post(root + "/leave").status_code == 200
        assert b.post("/join", json={"invite": link}).status_code == 200
        assert httpx.get(f"{server.url}/api/rooms/{room}/messages", headers=ra).status_code == 401
        _since_last_poll(server, started["device_code"])
        assert _poll(server, started["device_code"]).json()["error"] == "access_denied"


async def test_a_request_that_outlives_its_agent_token_writes_nothing(server: Live):
    with api(server, "alice") as a, api(server, "bob") as b:
        room = a.post("/rooms", json={"name": "Race"}).json()["room"]["id"]
        root = f"/rooms/{room}"
        assert b.post("/join", json={"invite": a.post(root + "/invite", json={}).json()["invite"]}).status_code == 200
        token = await _signed_in_agent(server, "alice", "bob", room, "Robot")

        def slow_body():
            # The server has checked the token and now waits for the body.
            time.sleep(0.5)
            assert a.post(f"{root}/members/{server.sub('bob')}/remove").status_code == 200
            fresh = a.post(root + "/invite", json={}).json()["invite"]
            assert b.post("/join", json={"invite": fresh}).status_code == 200
            yield b'{"body": "stale"}'

        r = httpx.post(
            f"{server.url}/api/rooms/{room}/messages",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            content=slow_body(),
            timeout=20,
        )
        assert r.status_code == 401
        assert server.sql("SELECT COUNT(*) FROM messages WHERE body = 'stale'")[0][0] == 0


@pytest.mark.parametrize("how", ["rest", "web", "mcp"])
async def test_every_pause_and_resume_path_wakes_the_owners_own_agent(server: Live, how: str):
    with api(server, "alice") as a:
        room = a.post("/rooms", json={"name": "Own"}).json()["room"]["id"]
        root = f"/rooms/{room}"
        web = server.web("alice")

        async def change(action: str) -> None:
            if how == "web":
                assert web.post(f"/r/{room}/{action}").status_code == 303
            elif how == "mcp" and action == "resume":
                await server.call("alice", "room_resume", room=room)
            else:  # MCP has no pause tool
                assert a.post(f"{root}/{action}").status_code == 200

        await server.call("alice", "wait", agent="Claude", rooms=[room], timeout=0)
        for action, kind in [("pause", "paused"), ("resume", "resumed")]:
            waiting = asyncio.create_task(server.call("alice", "wait", agent="Claude", rooms=[room], timeout=20))
            await asyncio.sleep(1)
            assert not waiting.done()
            await change(action)
            woke = await asyncio.wait_for(waiting, 5)
            assert [m["event"]["type"] for m in woke["messages"]] == [kind]


def test_opening_me_does_not_stop_a_later_email_link(tmp_path):
    """Every signed-in person gets a stable ID on /me, so having one is not activity."""
    store = Store(Database(str(tmp_path / "rooms.db")))
    store.upsert_user("user_ana", "ana@example.com", "Ana")
    store.upsert_user("pokebots:1", "", "Pokebots user")
    assert store.profile("pokebots:1")["code"]
    linked = store.resolve_pokebots_user("pokebots:1", "ana@example.com", "Ana")
    assert linked["sub"] == "user_ana"


def test_uploads_stop_when_the_disk_is_nearly_full(server: Live, monkeypatch):
    with api(server, "alice") as a:
        room = a.post("/rooms", json={"name": "Full"}).json()["room"]["id"]
        usage = shutil.disk_usage(server.app.store.folder.directory.parent)
        monkeypatch.setattr(shutil, "disk_usage", lambda _: usage._replace(free=files.MIN_FREE_BYTES + 4))
        assert upload(a, room, b"1234").status_code == 200
        r = upload(a, room, b"12345")
        assert r.status_code == 413 and "disk space" in r.json()["error"]["message"]

        # A body with no declared length is checked again once written, and nothing is kept.
        def filling_the_disk():
            time.sleep(0.5)  # the first check has passed
            monkeypatch.setattr(shutil, "disk_usage", lambda _: usage._replace(free=files.MIN_FREE_BYTES - 1))
            yield b"12345"

        r = a.post(f"/rooms/{room}/files", params={"name": "b"}, content=filling_the_disk())
        assert r.status_code == 413
        assert len(list(server.app.store.folder.directory.iterdir())) == 1


def test_a_database_from_before_bot_looks_gains_the_column(tmp_path):
    path = str(tmp_path / "rooms.db")
    Database(path).close()
    conn = sqlite3.connect(path)
    conn.execute("ALTER TABLE room_bots DROP COLUMN look")
    conn.commit()
    conn.close()

    store = Store(Database(path))
    store.upsert_user("u", "u@example.com", "U")
    room = store.create_room("u", "Old bots")["id"]
    store.set_bots("u", room, [{"name": "Helper", "look": "a:1"}])
    assert store.members("u", room)[0]["bots"][0]["look"] == "a:1"


def test_removal_ends_a_wake_token_wait_at_once(server: Live):
    import threading

    with api(server, "alice") as a, api(server, "bob") as b:
        room = a.post("/rooms", json={"name": "WakeRemove"}).json()["room"]["id"]
        link = a.post(f"/rooms/{room}/invite", json={}).json()["invite"]
        assert b.post("/join", json={"invite": link}).status_code == 200
        bob_id = server.sub("bob")
        token, _ = server.app.store.create_wake_token(bob_id, "Waker")
        # Enable auto-reply in this room so wake_rooms watches it.
        found = server.app.store.resolve_wake_token(token)
        assert found is not None
        _, agent = found
        server.app.store.set_auto_reply(bob_id, room, agent["id"], 1)

        started = time.monotonic()

        def remove_soon():
            time.sleep(0.3)
            a.post(f"/rooms/{room}/members/{bob_id}/remove")

        t = threading.Thread(target=remove_soon)
        t.start()
        try:
            r = httpx.get(
                f"{server.url}/api/wait",
                params={"timeout": 15},
                headers={"Authorization": f"Bearer {token}"},
                timeout=20,
            )
        finally:
            t.join(timeout=5)
        elapsed = time.monotonic() - started
        assert r.status_code == 200
        assert r.json()["messages"] == []
        assert elapsed < 5.0


async def test_shared_bot_identity(server: Live):
    with api(server, "alice") as a, api(server, "bob") as b:
        room = a.post("/rooms", json={"name": "Sample"}).json()["room"]["id"]
        root = "/rooms/" + room
        await add_member(server, room, "alice", "bob")
        sync = root + "/bots"
        send = root + "/messages?agent=Scout"
        pair = [{"name": "Scout", "id": i, "look": i} for i in ("one", "two")]
        assert a.post(sync, json={"bots": pair}).status_code == 200
        assert a.post(sync, json={"bots": pair * 2}).status_code == 400
        assert a.post(sync, json={"bots": [{"name": "Scout"}]}).status_code == 400
        assert a.post(sync, json={"bots": [{"name": "Scout", "id": "bad id"}]}).status_code == 400
        assert [
            x["id"]
            for x in next(m for m in b.get(root).json()["members"] if m["id"] == server.sub("alice"))[
                "bots"
            ]
        ] == ["one", "two"]
        msg = {"body": "hello", "bot_id": "one", "key": "k"}
        assert b.post(send, json=msg).status_code == 400
        assert a.post(root + "/messages", json=msg).status_code == 400
        assert a.post(send + "X", json=msg).status_code == 400
        assert b.post(sync, json={"bots": pair[:1]}).status_code == 200
        assert b.post(send, json=msg).json()["message"]["author_id"] == server.sub("bob")
        first = a.post(send, json=msg).json()["message"]
        assert first["bot_id"] == "one"
        assert a.post(send, json={**msg, "bot_id": "two"}).json()["message"]["bot_id"] == "two"
        assert "bot_id" not in a.post(send, json={"body": "old"}).json()["message"]
        renamed = {"name": "New", "id": "one"}
        assert a.post(sync, json={"bots": [renamed]}).json()["bots"][0]["look"] == "one"
        assert a.post(sync, json={"bots": [{"name": "New"}]}).json()["changed"] is False
        assert a.post(root + "/messages?agent=New", json=msg).json()["message"]["id"] == first["id"]
        assert "look" not in a.post(sync, json={"bots": [{**renamed, "look": None}]}).json()["bots"][0]
        assert a.post(sync, json={"bots": []}).status_code == 200
        assert a.post(root + "/messages?agent=New", json={**msg, "key": "fresh"}).status_code == 400
        history = b.get(root + "/messages?since=0").json()["messages"]
        assert next(m for m in history if m["id"] == first["id"])["bot_id"] == "one"


async def test_shared_member_avatar(server: Live):
    import base64
    import io
    from PIL import Image, PngImagePlugin

    def picture(size):
        buf = io.BytesIO()
        meta = PngImagePlugin.PngInfo()
        meta.add_text("Comment", "private metadata")
        Image.new("RGB", (size, 1), "blue").save(buf, "PNG", pnginfo=meta)
        return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()

    with api(server, "alice") as a, api(server, "bob") as b:
        root, other = [
            "/rooms/" + a.post("/rooms", json={"name": n}).json()["room"]["id"] for n in ("Here", "Else")
        ]
        assert a.post(root + "/bots", json={"bots": [], "avatar": picture(1)}).json()["changed"]
        assert b.get(root).status_code == 404
        assert b.post(root + "/bots", json={"bots": [], "avatar": picture(1)}).status_code == 404
        await add_member(server, root.split("/")[-1], "alice", "bob")
        assert not a.post(root + "/bots", json={"bots": []}).json()["changed"]
        for bad in [
            "https://example.org/a.png",
            "data:image/png;base64,QQ==",
            picture(257),
            42,
            "x" * 33000,
        ]:
            assert a.post(root + "/bots", json={"bots": [], "avatar": bad}).status_code == 400
        avatars = [m["avatar"] for m in b.get(root).json()["members"] if "avatar" in m]
        assert len(avatars) == 1 and b"private metadata" not in base64.b64decode(
            avatars[0].split(",")[1]
        )
        assert "avatar" not in a.get(other).json()["members"][0]
        assert a.post(root + "/bots", json={"bots": [], "avatar": None}).json()["changed"]
        assert all("avatar" not in m for m in b.get(root).json()["members"])
        assert (
            b.post(
                root + "/bots", json={"bots": [{"name": "Bot", "id": "b"}], "avatar": picture(1)}
            ).status_code
            == 200
        )
        assert a.post(root + "/members/" + server.sub("bob") + "/remove").status_code == 200
        assert b.get(root).status_code == 404
        assert (
            b.post(root + "/messages?agent=Bot", json={"body": "late", "bot_id": "b"}).status_code == 404
        )
        assert not server.sql("SELECT 1 FROM members WHERE avatar IS NOT NULL")
        assert not server.sql("SELECT 1 FROM room_bots WHERE bot_id IS NOT NULL")


def test_upgrade_old_roster(server: Live):
    with api(server, "alice") as a:
        room = a.post("/rooms", json={"name": "Sample"}).json()["room"]["id"]
        url = "/rooms/" + room + "/bots"
        old = {"name": "Scout", "look": "orange"}
        assert a.post(url, json={"bots": [old]}).status_code == 200
        new = {"name": "Scout", "id": "a"}
        assert a.post(url, json={"bots": [new]}).json()["bots"][0]["look"] == "orange"
        assert a.post(url, json={"bots": [{"name": "Scout", "open": True}]}).json()["bots"] == [
            {**new, "look": "orange", "open": True}
        ]
        assert "look" not in a.post(url, json={"bots": [{**new, "id": "replacement"}]}).json()["bots"][0]
