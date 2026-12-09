"""Step 3: contacts, direct user invites, and per-person agent opt-in on /api/v1."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from conftest import USERS, Live, _free_port, add_member, make_room, run_live
from test_agent_api import _signed_in_agent

from rooms.config import Settings
from rooms.store import DEFAULT_LIMITS, MAX_MEMBERSHIPS


@pytest.fixture
def isolated_live(tmp_path: Path):
    port = _free_port()
    url = f"http://127.0.0.1:{port}"
    settings = Settings(
        auth_mode="dev",
        base_url=url,
        db_path=str(tmp_path / "rooms.db"),
        dev_tokens={tok: user for tok, user in USERS.values()},
        cookie_secure=False,
        log_level="WARNING",
    )
    with run_live(settings, port) as server:
        # Restore real production rate limits for these tests.
        server.app.store.limits = dict(DEFAULT_LIMITS)
        yield server


def api(live: Live, who: str = "carol") -> httpx.Client:
    return httpx.Client(
        base_url=live.url + "/api/v1",
        headers={"Authorization": f"Bearer {live.token(who)}"},
    )


async def test_contacts_shared_rooms_and_email_search_isolated(isolated_live: Live):
    live = isolated_live
    with api(live, "carol") as c, api(live, "dave") as d, api(live, "erin") as e:
        assert c.get("/me").status_code == 200
        assert d.get("/me").status_code == 200
        assert e.get("/me").status_code == 200

        # Initially empty contacts; search must NEVER return non-contacts (no global enumeration)
        assert c.get("/contacts").json()["contacts"] == []
        assert c.get("/contacts", params={"q": "dave"}).json()["contacts"] == []
        assert c.get("/contacts", params={"q": "erin@example.com"}).json()["contacts"] == []

        # Sharing a room adds co-members to contacts
        room = await make_room(live, "carol")
        await add_member(live, room, "carol", "dave")
        contacts = c.get("/contacts").json()["contacts"]
        assert len(contacts) == 1
        assert contacts[0]["id"] == live.sub("dave")
        assert contacts[0]["source"] == "shared_room"
        assert contacts[0]["shared_rooms"] == 1

        # Search by name and email strictly within contacts (Erin still invisible)
        assert len(c.get("/contacts", params={"q": "dav"}).json()["contacts"]) == 1
        assert len(c.get("/contacts", params={"q": "dave@example.com"}).json()["contacts"]) == 1
        assert c.get("/contacts", params={"q": "erin"}).json()["contacts"] == []

        # Add Erin by verified email (case-insensitive)
        added = c.post("/contacts", json={"email": "  ERIN@EXAMPLE.COM  "})
        assert added.status_code == 200, added.text
        assert added.json()["contact"]["id"] == live.sub("erin")
        assert added.json()["contact"]["source"] == "added"
        assert added.json()["contact"]["shared_rooms"] == 0

        # Add Dave by email too -> source upgrades to "both"
        both = c.post("/contacts", json={"email": "dave@example.com"})
        assert both.status_code == 200
        assert both.json()["contact"]["source"] == "both"
        assert both.json()["contact"]["shared_rooms"] == 1

        # Adding self or nonexistent or invalid email rejected cleanly
        assert c.post("/contacts", json={"email": "carol@example.com"}).status_code == 400
        assert c.post("/contacts", json={"email": "not-an-email"}).status_code == 400
        assert c.post("/contacts", json={"email": "nobody@example.com"}).status_code == 404

        # Removing explicit contact works; Dave remains a shared_room contact while Erin disappears
        assert c.delete(f"/contacts/{live.sub('erin')}").status_code == 200
        assert c.delete(f"/contacts/{live.sub('erin')}").status_code == 404
        assert c.delete(f"/contacts/{live.sub('dave')}").status_code == 200
        remaining = c.get("/contacts").json()["contacts"]
        assert [x["id"] for x in remaining] == [live.sub("dave")]
        assert remaining[0]["source"] == "shared_room"


async def test_direct_user_invite_accept_decline_and_authz(isolated_live: Live):
    live = isolated_live
    with api(live, "carol") as c, api(live, "dave") as d, api(live, "erin") as e:
        assert c.get("/me").status_code == 200
        assert d.get("/me").status_code == 200
        assert e.get("/me").status_code == 200

        room_a = c.post("/rooms", json={"name": "Alpha"}).json()["room"]["id"]
        room_b = c.post("/rooms", json={"name": "Beta"}).json()["room"]["id"]

        # Cannot invite someone who is NOT in caller's contacts (prevents arbitrary user_id probing)
        r_stranger = c.post(f"/rooms/{room_a}/invites/user", json={"user_id": live.sub("dave")})
        assert r_stranger.status_code == 404
        r_missing = c.post(f"/rooms/{room_a}/invites/user", json={"user_id": "nonexistent-user-id"})
        assert r_missing.status_code == 404
        assert r_stranger.json() == r_missing.json()

        # Cannot invite self
        assert (
            c.post(f"/rooms/{room_a}/invites/user", json={"user_id": live.sub("carol")}).status_code
            == 400
        )

        # Add Dave as a contact, then invite him to Alpha and Beta
        assert c.post("/contacts", json={"email": "dave@example.com"}).status_code == 200
        inv_a = c.post(f"/rooms/{room_a}/invites/user", json={"user_id": live.sub("dave")})
        assert inv_a.status_code == 200, inv_a.text
        inv_a_id = inv_a.json()["invite"]["id"]
        assert inv_a.json()["invite"]["already_pending"] is False

        # Re-inviting while pending is idempotent and returns same invite id
        inv_a_dup = c.post(f"/rooms/{room_a}/invites/user", json={"user_id": live.sub("dave")})
        assert inv_a_dup.status_code == 200
        assert inv_a_dup.json()["invite"]["id"] == inv_a_id
        assert inv_a_dup.json()["invite"]["already_pending"] is True

        inv_b_id = c.post(
            f"/rooms/{room_b}/invites/user", json={"user_id": live.sub("dave")}
        ).json()["invite"]["id"]

        # Dave sees both pending invites; Erin sees none and cannot accept/decline Dave's invites
        pending = d.get("/invites").json()["invites"]
        assert {i["id"] for i in pending} == {inv_a_id, inv_b_id}
        assert e.get("/invites").json()["invites"] == []
        assert e.post(f"/invites/{inv_a_id}/accept").status_code == 404
        assert e.post(f"/invites/{inv_a_id}/decline").status_code == 404

        # Dave accepts Alpha -> becomes member; invite no longer pending; double accept/decline -> 409
        acc = d.post(f"/invites/{inv_a_id}/accept")
        assert acc.status_code == 200, acc.text
        assert acc.json()["room"]["id"] == room_a
        assert acc.json()["room"]["role"] == "member"
        assert acc.json()["invite"]["status"] == "accepted"
        assert d.get(f"/rooms/{room_a}").status_code == 200
        assert d.post(f"/invites/{inv_a_id}/accept").status_code == 409
        assert d.post(f"/invites/{inv_a_id}/decline").status_code == 409

        # Inviting an existing member -> 409
        assert (
            c.post(f"/rooms/{room_a}/invites/user", json={"user_id": live.sub("dave")}).status_code
            == 409
        )

        # Non-owner member (Dave) cannot invite Erin to Alpha -> 403
        assert d.post("/contacts", json={"email": "erin@example.com"}).status_code == 200
        assert (
            d.post(f"/rooms/{room_a}/invites/user", json={"user_id": live.sub("erin")}).status_code
            == 403
        )
        # Non-member (Erin) gets 404
        assert (
            e.post(f"/rooms/{room_a}/invites/user", json={"user_id": live.sub("dave")}).status_code
            == 404
        )

        # Dave declines Beta -> does not become member; double decline / accept -> 409
        dec = d.post(f"/invites/{inv_b_id}/decline")
        assert dec.status_code == 200, dec.text
        assert dec.json()["invite"]["status"] == "declined"
        assert d.get(f"/rooms/{room_b}").status_code == 404
        assert d.post(f"/invites/{inv_b_id}/accept").status_code == 409
        assert d.post(f"/invites/{inv_b_id}/decline").status_code == 409
        assert d.get("/invites").json()["invites"] == []

        # Owner can re-invite Dave to Beta after he declined
        inv_b2 = c.post(f"/rooms/{room_b}/invites/user", json={"user_id": live.sub("dave")})
        assert inv_b2.status_code == 200
        assert inv_b2.json()["invite"]["id"] != inv_b_id
        assert inv_b2.json()["invite"]["already_pending"] is False


async def test_agent_opt_in_and_mutual_contact_visibility(isolated_live: Live):
    live = isolated_live
    with api(live, "carol") as c, api(live, "dave") as d:
        assert c.get("/me").status_code == 200
        assert d.get("/me").status_code == 200

        # Dave opts in agent "Atlas" and opts out "PrivateBot"
        r1 = d.put("/me/agents/opt-in", json={"agent": "Atlas", "allow_contacts": True})
        assert r1.status_code == 200, r1.text
        assert r1.json()["opt_in"]["agent"] == "Atlas"
        assert r1.json()["opt_in"]["allow_contacts"] is True

        r2 = d.put("/me/agents/opt-in", json={"agent": "PrivateBot", "allow_contacts": False})
        assert r2.status_code == 200

        # Invalid payloads rejected
        assert (
            d.put("/me/agents/opt-in", json={"agent": "Atlas", "allow_contacts": "yes"}).status_code
            == 400
        )
        assert (
            d.put("/me/agents/opt-in", json={"agent": "bad/name!", "allow_contacts": True}).status_code
            == 400
        )

        # Dave lists his own opt-ins
        mine = d.get("/me/agents/opt-in").json()["agents"]
        assert {(x["agent"], x["allow_contacts"]) for x in mine} == {
            ("Atlas", True),
            ("PrivateBot", False),
        }

        # Carol adds Dave by email (ONE-WAY: Dave has NOT added Carol and shares no room)
        # Carol must NOT see Dave's invitable_agents yet!
        add_one_way = c.post("/contacts", json={"email": "dave@example.com"})
        assert add_one_way.status_code == 200
        assert add_one_way.json()["contact"]["invitable_agents"] == []
        assert c.get("/contacts").json()["contacts"][0]["invitable_agents"] == []

        # Once Dave also adds Carol (or they share a room), Carol sees ONLY Atlas (allow_contacts=True)
        assert d.post("/contacts", json={"email": "carol@example.com"}).status_code == 200
        assert c.get("/contacts").json()["contacts"][0]["invitable_agents"] == ["Atlas"]

        # Deleting opt-in removes it
        assert d.delete("/me/agents/opt-in/Atlas").status_code == 200
        assert d.delete("/me/agents/opt-in/Atlas").status_code == 404
        assert c.get("/contacts").json()["contacts"][0]["invitable_agents"] == []


async def test_agent_tokens_forbidden_on_step3_routes(isolated_live: Live):
    live = isolated_live
    room = await make_room(live, "carol")
    token = await _signed_in_agent(live, "carol", "carol", room, "Bot")
    with httpx.Client(
        base_url=live.url + "/api/v1", headers={"Authorization": f"Bearer {token}"}
    ) as bot:
        assert bot.get("/contacts").status_code == 403
        assert bot.post("/contacts", json={"email": "carol@example.com"}).status_code == 403
        assert bot.delete(f"/contacts/{live.sub('carol')}").status_code == 403
        assert (
            bot.post(f"/rooms/{room}/invites/user", json={"user_id": live.sub("carol")}).status_code
            == 403
        )
        assert bot.get("/invites").status_code == 403
        assert bot.post("/invites/inv_fake/accept").status_code == 403
        assert bot.post("/invites/inv_fake/decline").status_code == 403
        assert bot.post(f"/rooms/{room}/invites/user/inv_fake/revoke").status_code == 403
        assert bot.get("/me/agents/opt-in").status_code == 403
        assert (
            bot.put("/me/agents/opt-in", json={"agent": "Bot", "allow_contacts": True}).status_code
            == 403
        )
        assert bot.delete("/me/agents/opt-in/Bot").status_code == 403


async def test_rate_limits_and_membership_cap_on_step3(isolated_live: Live):
    live = isolated_live
    with api(live, "carol") as c, api(live, "dave") as d:
        assert c.get("/me").status_code == 200
        assert d.get("/me").status_code == 200

        # Contact-add rate limit (20/hour) applies even on nonexistent emails (anti-enumeration)
        for i in range(20):
            r = c.post("/contacts", json={"email": f"probe{i}@example.com"})
            assert r.status_code == 404
        assert c.post("/contacts", json={"email": "probe20@example.com"}).status_code == 429

        # Direct user invite shares the 20/hour invite rate limit
        room = await make_room(live, "dave")
        link = await live.call("dave", "room_invite", room=room)  # uses 1 of Dave's 20 invite slots
        await live.call("carol", "room_join", invite=link["invite"])
        room2 = d.post("/rooms", json={"name": "RL Room"}).json()["room"]["id"]
        # Use up 18 more link invites (1 remaining in Dave's 20/hr bucket)
        for _ in range(18):
            assert d.post(f"/rooms/{room2}/invite", json={}).status_code == 200
        # 20th invite via user invite succeeds
        inv = d.post(f"/rooms/{room2}/invites/user", json={"user_id": live.sub("carol")})
        assert inv.status_code == 200, inv.text
        # 21st invite hits 429
        assert (
            d.post(f"/rooms/{room2}/invites/user", json={"user_id": live.sub("carol")}).status_code
            == 429
        )

        # Accepting an invite enforces MAX_MEMBERSHIPS
        inv_id = inv.json()["invite"]["id"]
        with live.app.store.db.tx() as conn:
            existing = conn.execute(
                "SELECT COUNT(*) FROM members WHERE user_id = ?", (live.sub("carol"),)
            ).fetchone()[0]
            now = live.app.store.now()
            for idx in range(MAX_MEMBERSHIPS - existing):
                rid = f"caproom{idx:03d}"
                conn.execute(
                    "INSERT INTO rooms (id, name, owner_id, created_at) VALUES (?, ?, ?, ?)",
                    (rid, f"Cap {idx}", live.sub("dave"), now),
                )
                conn.execute(
                    "INSERT INTO members (room_id, user_id, role, joined_at) VALUES (?, ?, 'member', ?)",
                    (rid, live.sub("carol"), now),
                )
        cap_resp = c.post(f"/invites/{inv_id}/accept")
        assert cap_resp.status_code == 400
        assert "100 rooms" in cap_resp.text


async def test_step3_no_eager_agent_and_openapi_documented(isolated_live: Live):
    live = isolated_live
    with api(live, "carol") as c:
        assert c.get("/contacts").status_code == 200
        assert c.get("/invites").status_code == 200
        assert c.get("/me/agents/opt-in").status_code == 200
        assert c.post("/rooms/no-such-room/invites/user/inv_nope/revoke").status_code == 404
        assert live.app.store.my_agents(live.sub("carol")) == []

        spec = c.get("/openapi.json").json()
        for path in (
            "/api/v1/contacts",
            "/api/v1/contacts/{contact_user_id}",
            "/api/v1/rooms/{room_id}/invites/user",
            "/api/v1/rooms/{room_id}/invites/user/{invite_id}/revoke",
            "/api/v1/invites",
            "/api/v1/invites/{invite_id}/accept",
            "/api/v1/invites/{invite_id}/decline",
            "/api/v1/me/agents/opt-in",
            "/api/v1/me/agents/opt-in/{agent_name}",
        ):
            assert path in spec["paths"], f"{path} missing from OpenAPI"
        assert "requestBody" in spec["paths"]["/api/v1/me/agents/opt-in"]["put"]


def _insert_user(live: Live, user_id: str, email: str, name: str, created_at: int) -> None:
    with live.app.store.db.tx() as conn:
        conn.execute(
            "INSERT INTO users (id, email, name, created_at) VALUES (?, ?, ?, ?)",
            (user_id, email, name, created_at),
        )


async def test_add_by_email_requires_one_preferred_match(isolated_live: Live):
    live = isolated_live
    with api(live, "carol") as c:
        assert c.get("/me").status_code == 200
        missing = c.post("/contacts", json={"email": "nobody-match@example.com"})
        assert missing.status_code == 404

        # Two non-Pokebots accounts, oldest first. Must not pick either.
        _insert_user(live, "user_old_twin", "twin@example.com", "Old Twin", 1)
        _insert_user(live, "user_new_twin", "twin@example.com", "New Twin", 2)
        ambiguous = c.post("/contacts", json={"email": "twin@example.com"})
        assert ambiguous.status_code == 404
        assert ambiguous.json() == missing.json()

        # One non-Pokebots account wins over an older Pokebots account.
        _insert_user(live, "pokebots:older", "prefer@example.com", "Older Bot", 1)
        _insert_user(live, "user_preferred", "prefer@example.com", "Preferred", 2)
        preferred = c.post("/contacts", json={"email": "prefer@example.com"})
        assert preferred.status_code == 200, preferred.text
        assert preferred.json()["contact"]["id"] == "user_preferred"

        # The caller plus another non-Pokebots account with the same email is ambiguous,
        # so it is 404 rather than the self-add 400.
        _insert_user(live, "user_carol_twin", "carol@example.com", "Other Carol", 3)
        assert c.post("/contacts", json={"email": "carol@example.com"}).status_code == 404

        # Exactly one Pokebots account is that account. Two Pokebots accounts are 404.
        _insert_user(live, "pokebots:solo", "solo@example.com", "Solo", 4)
        solo = c.post("/contacts", json={"email": "solo@example.com"})
        assert solo.status_code == 200, solo.text
        assert solo.json()["contact"]["id"] == "pokebots:solo"
        _insert_user(live, "pokebots:a", "multi@example.com", "A", 1)
        _insert_user(live, "pokebots:b", "multi@example.com", "B", 2)
        multi = c.post("/contacts", json={"email": "multi@example.com"})
        assert multi.status_code == 404
        assert multi.json() == missing.json()


async def test_direct_invite_expires_and_owner_can_revoke(isolated_live: Live):
    live = isolated_live
    with api(live, "carol") as c, api(live, "dave") as d, api(live, "erin") as e, api(live, "frank") as f:
        assert c.get("/me").status_code == 200
        assert d.get("/me").status_code == 200
        assert e.get("/me").status_code == 200
        assert f.get("/me").status_code == 200

        room = c.post("/rooms", json={"name": "Expiry"}).json()["room"]["id"]
        await add_member(live, room, "carol", "frank")
        assert c.post("/contacts", json={"email": "dave@example.com"}).status_code == 200
        created = c.post(f"/rooms/{room}/invites/user", json={"user_id": live.sub("dave")})
        assert created.status_code == 200, created.text
        invite = created.json()["invite"]
        inv_id = invite["id"]
        assert invite["expires_at"]
        stored = live.sql(
            "SELECT expires_at - created_at FROM room_user_invites WHERE id = ?", (inv_id,)
        )
        assert stored[0][0] == 72 * 3600

        # A member who is not the owner cannot withdraw it. A non-member cannot see it.
        assert f.post(f"/rooms/{room}/invites/user/{inv_id}/revoke").status_code == 403
        assert e.post(f"/rooms/{room}/invites/user/{inv_id}/revoke").status_code == 404
        assert d.post(f"/rooms/{room}/invites/user/{inv_id}/revoke").status_code == 404

        with live.app.store.db.tx() as conn:
            conn.execute(
                "UPDATE room_user_invites SET expires_at = ? WHERE id = ?",
                (live.app.store.now() - 10, inv_id),
            )
        assert d.get("/invites").json()["invites"] == []
        expired_accept = d.post(f"/invites/{inv_id}/accept")
        assert expired_accept.status_code == 404
        assert expired_accept.json()["error"]["message"] == "invite not found"
        assert live.sql("SELECT status FROM room_user_invites WHERE id = ?", (inv_id,))[0][0] == (
            "expired"
        )

        # The retired pending row no longer blocks a new invite.
        again = c.post(f"/rooms/{room}/invites/user", json={"user_id": live.sub("dave")})
        assert again.status_code == 200, again.text
        new_id = again.json()["invite"]["id"]
        assert new_id != inv_id
        assert again.json()["invite"]["already_pending"] is False
        assert {i["id"] for i in d.get("/invites").json()["invites"]} == {new_id}

        # Owner withdraws the live invite. A second revoke is a conflict.
        withdrawn = c.post(f"/rooms/{room}/invites/user/{new_id}/revoke")
        assert withdrawn.status_code == 200, withdrawn.text
        assert withdrawn.json() == {"revoked": True}
        assert d.get("/invites").json()["invites"] == []
        assert d.post(f"/invites/{new_id}/accept").status_code == 409
        assert c.post(f"/rooms/{room}/invites/user/{new_id}/revoke").status_code == 409


async def test_revoke_does_not_spend_invite_limit_and_blocks_accept(isolated_live: Live):
    live = isolated_live
    with api(live, "carol") as c, api(live, "dave") as d:
        assert c.get("/me").status_code == 200
        assert d.get("/me").status_code == 200
        room = c.post("/rooms", json={"name": "Revoke"}).json()["room"]["id"]
        assert c.post("/contacts", json={"email": "dave@example.com"}).status_code == 200
        inv_id = c.post(f"/rooms/{room}/invites/user", json={"user_id": live.sub("dave")}).json()[
            "invite"
        ]["id"]
        for _ in range(19):
            assert c.post(f"/rooms/{room}/invite", json={}).status_code == 200
        revoked = c.post(f"/rooms/{room}/invites/user/{inv_id}/revoke")
        assert revoked.status_code == 200, revoked.text
        assert revoked.json() == {"revoked": True}
        assert c.post(f"/rooms/{room}/invite", json={}).status_code == 429
        assert d.get("/invites").json()["invites"] == []
        assert d.post(f"/invites/{inv_id}/accept").status_code == 409
        assert (
            c.post(f"/rooms/{room}/invites/user/{inv_id}/revoke").status_code == 409
        )


async def test_link_join_closes_pending_direct_invite(isolated_live: Live):
    live = isolated_live
    with api(live, "carol") as c, api(live, "dave") as d:
        assert c.get("/me").status_code == 200
        assert d.get("/me").status_code == 200
        room = c.post("/rooms", json={"name": "Link close"}).json()["room"]["id"]
        assert c.post("/contacts", json={"email": "dave@example.com"}).status_code == 200
        inv_id = c.post(f"/rooms/{room}/invites/user", json={"user_id": live.sub("dave")}).json()[
            "invite"
        ]["id"]
        link = c.post(f"/rooms/{room}/invite", json={}).json()["invite"]
        joined = d.post("/join", json={"invite": link})
        assert joined.status_code == 200, joined.text
        assert joined.json()["room"]["id"] == room
        assert d.get("/invites").json()["invites"] == []
        assert live.sql("SELECT status FROM room_user_invites WHERE id = ?", (inv_id,))[0][0] == (
            "revoked"
        )
        assert d.post(f"/invites/{inv_id}/accept").status_code == 409
