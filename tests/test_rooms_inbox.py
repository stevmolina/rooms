"""Homepage inbox: ordering, combined filters, search, personal pins, Needs you, and permissions."""

from __future__ import annotations

import re

from pathlib import Path

import pytest
from conftest import USERS, Live, _free_port, add_member, make_room, run_live

from rooms.config import Settings
from rooms.db import Database
from rooms.store import STATUS_STALE_SECONDS, Store, filter_and_sort_inbox


@pytest.fixture
def inbox_live(tmp_path: Path):
    """Dedicated live server so inbox tests start with an empty DB and never touch session caps."""
    port = _free_port()
    url = f"http://127.0.0.1:{port}"
    settings = Settings(
        auth_mode="dev",
        base_url=url,
        db_path=str(tmp_path / "inbox.db"),
        dev_tokens={tok: user for tok, user in USERS.values()},
        cookie_secure=False,
        log_level="WARNING",
    )
    with run_live(settings, port) as server:
        yield server


def _make_store():
    clock = [1_700_000_000]
    db = Database(":memory:")
    store = Store(db, clock=lambda: float(clock[0]))
    store.limits = {k: (100_000, w) for k, (_, w) in store.limits.items()}
    return store, clock


def _visible_room_ids(html: str) -> list[str]:
    """Return data-room ids of every visible (non-hidden) inbox row in DOM order."""
    out = []
    for m in re.finditer(r"<li class=\"inbox-row[^\"]*\"([^>]*)>", html):
        attrs = m.group(1)
        if re.search(r"\bhidden\b", attrs):
            continue
        rid = re.search(r'data-room="([^"]+)"', attrs)
        if rid:
            out.append(rid.group(1))
    return out


def test_inbox_ordering_recent_created_alphabetical_and_unread():
    store, t = _make_store()
    store.ensure_user("u1", "alice@example.com", "Alice")
    store.ensure_user("u2", "bob@example.com", "Bob")

    t[0] = 1000
    r_zeta = store.create_room("u1", "Zeta room")
    with store.db.tx() as c:
        c.execute("INSERT INTO members (room_id, user_id, role, joined_at) VALUES (?, ?, 'member', ?)", (r_zeta["id"], "u2", t[0]))

    t[0] = 2000
    r_alpha = store.create_room("u1", "Alpha room")
    with store.db.tx() as c:
        c.execute("INSERT INTO members (room_id, user_id, role, joined_at) VALUES (?, ?, 'member', ?)", (r_alpha["id"], "u2", t[0]))

    t[0] = 3000
    r_mid = store.create_room("u1", "Mid room")
    with store.db.tx() as c:
        c.execute("INSERT INTO members (room_id, user_id, role, joined_at) VALUES (?, ?, 'member', ?)", (r_mid["id"], "u2", t[0]))

    # Activity: Zeta gets 1 message at t=5000, Alpha gets 3 messages up to t=4500.
    t[0] = 4000
    store.send("u2", r_alpha["id"], "m1")
    t[0] = 4200
    store.send("u2", r_alpha["id"], "m2")
    t[0] = 4500
    store.send("u2", r_alpha["id"], "m3")
    t[0] = 5000
    store.send("u2", r_zeta["id"], "latest message")

    # Newly created empty room at t=6000 must appear immediately at the top in default sort.
    t[0] = 6000
    r_fresh = store.create_room("u1", "Fresh empty")

    inbox = store.list_inbox("u1")
    # Default: recent (latest message desc, creation time for empty rooms)
    assert [r["id"] for r in inbox] == [r_fresh["id"], r_zeta["id"], r_alpha["id"], r_mid["id"]]
    assert inbox[0]["last_message"] is None and inbox[0]["activity_at"] == 6000
    assert inbox[1]["last_message"]["preview"] == "latest message"

    # Newest created
    by_created = filter_and_sort_inbox(inbox, sort="created")
    assert [r["id"] for r in by_created] == [r_fresh["id"], r_mid["id"], r_alpha["id"], r_zeta["id"]]

    # Alphabetical
    by_name = filter_and_sort_inbox(inbox, sort="name")
    assert [r["id"] for r in by_name] == [r_alpha["id"], r_fresh["id"], r_mid["id"], r_zeta["id"]]

    # Most unread (Alpha has 3, Zeta has 1, Fresh & Mid have 0 tie-broken by activity desc)
    by_unread = filter_and_sort_inbox(inbox, sort="unread")
    assert [r["id"] for r in by_unread] == [r_alpha["id"], r_zeta["id"], r_fresh["id"], r_mid["id"]]

    # Pinning Mid floats it to the top across all sort modes
    assert store.set_room_pin("u1", r_mid["id"], True) is True
    inbox_pinned = store.list_inbox("u1")
    assert inbox_pinned[0]["id"] == r_mid["id"] and inbox_pinned[0]["pinned"] is True
    assert filter_and_sort_inbox(inbox_pinned, sort="name")[0]["id"] == r_mid["id"]
    assert filter_and_sort_inbox(inbox_pinned, sort="unread")[0]["id"] == r_mid["id"]

    # Unpinning restores natural order
    assert store.toggle_room_pin("u1", r_mid["id"]) is False
    assert [r["id"] for r in store.list_inbox("u1")] == [r_fresh["id"], r_zeta["id"], r_alpha["id"], r_mid["id"]]


def test_needs_you_signals_and_combined_filters():
    store, t = _make_store()
    store.ensure_user("u1", "steven@example.com", "Steven Molina")
    store.ensure_user("u2", "renzo@example.com", "Renzo")

    t[0] = 1000
    r_agent = store.create_room("u1", "Launch checklist")
    r_mention = store.create_room("u1", "Launch design")
    r_paused = store.create_room("u1", "Launch paused")
    r_other_agent = store.create_room("u1", "Other agent room")
    for r in (r_agent, r_mention, r_paused, r_other_agent):
        with store.db.tx() as c:
            c.execute("INSERT INTO members (room_id, user_id, role, joined_at) VALUES (?, ?, 'member', ?)", (r["id"], "u2", t[0]))

    # 1. Own agent asks for u1 (fresh needs_you status)
    t[0] = 2000
    store.set_status("u1", r_agent["id"], "Claude", "needs_you", "Approve DNS")

    # 2. Unread @mention of Steven in r_mention
    t[0] = 2100
    store.send("u2", r_mention["id"], "@Steven can you look at the header?")

    # 3. Paused room with unread message + pinned
    t[0] = 2200
    store.send("u2", r_paused["id"], "Hold on this for now")
    store.pause("u1", r_paused["id"], "waiting")
    store.set_room_pin("u1", r_paused["id"], True)

    # 4. Someone ELSE's agent asking for THEM must NOT trigger Needs you for u1
    t[0] = 2300
    store.set_status("u2", r_other_agent["id"], "Codex", "needs_you", "For Renzo only")
    # Self-mention by u1 as a human must NOT trigger Needs you either
    store.send("u1", r_other_agent["id"], "Note to @Steven myself")

    inbox = store.list_inbox("u1")
    by_id = {r["id"]: r for r in inbox}

    assert by_id[r_agent["id"]]["needs_you"] is True
    assert by_id[r_agent["id"]]["needs_you_label"] == "Claude needs you"
    assert by_id[r_agent["id"]]["needs_you_note"] == "Approve DNS"

    assert by_id[r_mention["id"]]["needs_you"] is True
    assert by_id[r_mention["id"]]["needs_you_label"] == "Mentioned you"
    assert by_id[r_mention["id"]]["unread_mentions"] == 1

    assert by_id[r_paused["id"]]["needs_you"] is False
    assert by_id[r_paused["id"]]["paused"] is True
    assert by_id[r_paused["id"]]["pinned"] is True

    assert by_id[r_other_agent["id"]]["needs_you"] is False

    # Combined filters: Needs you + search "design"
    assert [r["id"] for r in filter_and_sort_inbox(inbox, flt="needs_you", q="design")] == [r_mention["id"]]
    # Unread + search "launch" + sort by name (pinned stays first, then alphabetical)
    unread_launch = filter_and_sort_inbox(inbox, flt="unread", q="launch", sort="name")
    assert [r["id"] for r in unread_launch] == [r_paused["id"], r_mention["id"]]
    # Pinned + search "paused"
    assert [r["id"] for r in filter_and_sort_inbox(inbox, flt="pinned", q="paused")] == [r_paused["id"]]
    # Paused + search miss -> empty
    assert filter_and_sort_inbox(inbox, flt="paused", q="design") == []

    # Reading r_mention clears unread AND clears the unread @mention Needs you signal
    store.recent_for_person("u1", r_mention["id"])
    after_read = {r["id"]: r for r in store.list_inbox("u1")}
    assert after_read[r_mention["id"]]["unread"] == 0
    assert after_read[r_mention["id"]]["needs_you"] is False

    # Stale agent needs_you (> 6 hours old) expires automatically
    t[0] = 2000 + STATUS_STALE_SECONDS + 10
    after_stale = {r["id"]: r for r in store.list_inbox("u1")}
    assert after_stale[r_agent["id"]]["needs_you"] is False


async def test_permissions_personal_pins_and_web_inbox_end_to_end(inbox_live: Live):
    live = inbox_live
    # Brand new user with zero rooms sees the empty state and New room action.
    empty_html = live.web("bob").get("/rooms").text
    assert "No rooms yet." in empty_html and 'href="#new-room"' in empty_html

    # Alice owns a private room with a secret message; Bob must never see it or its preview.
    secret = await make_room(live, "alice", name="Alice private secret", notice="Hidden notice")
    alice = live.web("alice")
    bob = live.web("bob")
    assert alice.post(f"/r/{secret}/send", {"body": "Super secret message body"}).status_code == 303

    # Shared room between Alice and Bob
    shared = await make_room(live, "alice", name="Shared inbox test")
    await add_member(live, shared, "alice", "bob")
    assert alice.post(f"/r/{shared}/send", {"body": "@Bob please review the inbox"}).status_code == 303

    # Bob's inbox shows shared room with preview + unread + Mentioned you, NEVER Alice's private room
    bob_html = bob.get("/rooms?tab=all").text
    assert shared in _visible_room_ids(bob_html)
    assert secret not in bob_html
    assert "Alice private secret" not in bob_html
    assert "Super secret message body" not in bob_html
    assert "Mentioned you" in bob_html
    assert "Alice:" in bob_html and "@Bob please review the inbox" in bob_html

    # Non-member cannot pin Alice's private room (gets 404, same as missing room)
    assert bob.post(f"/r/{secret}/pin").status_code == 404
    assert bob.post("/r/r_doesnotexist/pin").status_code == 404

    # CSRF & Origin checks enforced on pin endpoint
    assert bob.post(f"/r/{shared}/pin", csrf=False).status_code == 403
    assert bob.post(f"/r/{shared}/pin", csrf="bad").status_code == 403
    assert (
        bob.post(
            f"/r/{shared}/pin",
            csrf=bob.csrf(),
            headers={"Origin": "https://evil.example"},
        ).status_code
        == 403
    )

    # Bob pins shared room via JSON fetch; Alice's view remains unpinned
    pin_resp = bob.post(f"/r/{shared}/pin", headers={"Accept": "application/json"})
    assert pin_resp.status_code == 200 and pin_resp.json() == {"room_id": shared, "pinned": True}

    bob_pinned = bob.get("/rooms?filter=pinned").text
    assert shared in _visible_room_ids(bob_pinned)

    alice_pinned = alice.get("/rooms?filter=pinned").text
    assert shared not in _visible_room_ids(alice_pinned)

    # Combined query params on /rooms (filter=needs_you & q=shared & view=grid)
    filtered_html = bob.get("/rooms?filter=needs_you&q=shared&view=grid").text
    assert 'data-view="grid"' in filtered_html
    assert _visible_room_ids(filtered_html) == [shared]

    # Opening the room clears Bob's unread count and unread mention signal
    assert bob.get(f"/r/{shared}").status_code == 200
    bob_after_read = bob.get("/rooms?filter=unread").text
    assert shared not in _visible_room_ids(bob_after_read)
    bob_needs_after = bob.get("/rooms?filter=needs_you").text
    assert shared not in _visible_room_ids(bob_needs_after)

    # Leaving the room removes it (and its preview) from Bob's inbox and revokes pin access
    assert bob.post(f"/r/{shared}/leave").status_code == 303
    bob_after_leave = bob.get("/rooms?tab=all").text
    assert shared not in bob_after_leave
    assert "@Bob please review the inbox" not in bob_after_leave
    assert bob.post(f"/r/{shared}/pin").status_code == 404


async def test_inbox_escapes_html_in_names_and_previews(inbox_live: Live):
    live = inbox_live
    room = await make_room(live, "carol", name='<b>XSS</b> room "1"')
    carol = live.web("carol")
    assert carol.post(f"/r/{room}/send", {"body": "<script>alert('xss')</script>"}).status_code == 303
    html = carol.get("/rooms?tab=all").text
    assert "<script>alert('xss')</script>" not in html
    assert "&lt;script&gt;alert(&#x27;xss&#x27;)&lt;/script&gt;" in html
    assert "<b>XSS</b>" not in html
    assert "&lt;b&gt;XSS&lt;/b&gt;" in html
    assert "innerHTML" not in html


async def test_pin_form_redirect_is_safe_and_checkins_ignore_mentions(inbox_live: Live):
    live = inbox_live
    # Project room check-in with @Dave must not trigger Needs you for Dave.
    out = await live.call("dave", "project_room", key="inbox-checkin-repo")
    proj_id = out["room"]["id"]
    await live.call(
        "dave", "send", room=proj_id, agent="Claude", body="started work for @Dave", checkin=True
    )
    inbox_entry = next(r for r in live.app.store.list_inbox(live.sub("dave")) if r["id"] == proj_id)
    assert inbox_entry["needs_you"] is False

    # Form POST (non-JSON) redirects back safely; external next URL falls back to /rooms.
    dave = live.web("dave")
    r_ok = dave.post(f"/r/{proj_id}/pin", {"next": "/rooms?filter=pinned"})
    assert r_ok.status_code == 303 and r_ok.headers["location"] == "/rooms?filter=pinned"
    r_bad = dave.post(f"/r/{proj_id}/pin", {"next": "https://evil.example/steal"})
    assert r_bad.status_code == 303 and r_bad.headers["location"] == "/rooms"

