"""Personal Home: Needs you, Favorites, Recent, agent sessions, personal archive, honest first use."""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

import pytest
from conftest import USERS, Live, _free_port, add_member, make_room, run_live

from rooms.config import Settings
from rooms.db import Database
from rooms.store import (
    HOME_RECENT_LIMIT,
    Store,
    build_home,
    filter_and_sort_inbox,
    is_agent_session_room,
)

BROWSER = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/17.4 Safari/605.1.15"
}
SESSION_A = "t3-3f9a1c2e-8d4b7a6e5c1f0b92"
SESSION_B = "t3-a07be155-2c91d3f4e8a60b7d"


def _store(path: str = ":memory:"):
    clock = [1_700_000_000]
    store = Store(Database(path), clock=lambda: float(clock[0]))
    store.limits = {k: (100_000, w) for k, (_, w) in store.limits.items()}
    store.ensure_user("u1", "dana@example.com", "Dana Whitfield")
    store.ensure_user("u2", "bob@example.com", "Bob")
    return store, clock


def _share(store: Store, room_id: str, user: str = "u2", at: int = 1) -> None:
    with store.db.tx() as c:
        c.execute(
            "INSERT OR IGNORE INTO members (room_id, user_id, role, joined_at) VALUES (?, ?, 'member', ?)",
            (room_id, user, at),
        )


def _ids(rows) -> list[str]:
    return [r["id"] for r in rows]


# ---- migration and first use -------------------------------------------------------------


def test_migration_adds_columns_keeps_data_and_backfills_nothing(tmp_path: Path):
    path = str(tmp_path / "old.db")
    store, t = _store(path)
    room = store.create_room("u1", "Old room")
    store.send("u1", room["id"], "hello")
    store.recent_for_person("u1", room["id"])  # an old-style read cursor exists
    store.db.close()

    # Rebuild the members table the way an older release had it: no archived_at, no visited_at.
    raw = sqlite3.connect(path)
    raw.executescript(
        """
        ALTER TABLE members RENAME TO members_new;
        CREATE TABLE members (
            room_id TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
            user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            role TEXT NOT NULL CHECK (role IN ('owner', 'member')),
            joined_at INTEGER NOT NULL, pinned_at INTEGER,
            PRIMARY KEY (room_id, user_id));
        INSERT INTO members SELECT room_id, user_id, role, joined_at, pinned_at FROM members_new;
        DROP TABLE members_new;
        """
    )
    raw.commit()
    cols = {r[1] for r in raw.execute("PRAGMA table_info(members)")}
    assert "archived_at" not in cols and "visited_at" not in cols
    raw.close()

    for _ in range(2):  # opening twice is a no-op the second time
        db = Database(path)
        cols = {r["name"] for r in db.all("PRAGMA table_info(members)")}
        assert {"archived_at", "visited_at"} <= cols
        s2 = Store(db)
        rooms = s2.list_inbox("u1")
        assert [r["name"] for r in rooms] == ["Old room"]
        assert rooms[0]["visited_at"] is None and rooms[0]["archived"] is False
        db.close()


def test_first_use_is_honest_recent_is_empty_even_with_old_read_cursors():
    store, t = _store()
    a = store.create_room("u1", "Read long ago")
    store.send("u1", a["id"], "hi")
    store.recent_for_person("u1", a["id"])  # sets a cursor, as every existing user has
    home = store.home_view("u1")
    assert home["recent"] == []
    assert home["has_visit_history"] is False
    assert home["total"] == 1


# ---- recent: human visits, ordering, reload ---------------------------------------------


def test_recent_is_last_eight_human_visits_newest_first_and_survives_reload(tmp_path: Path):
    path = str(tmp_path / "r.db")
    store, t = _store(path)
    rooms = []
    for i in range(11):
        t[0] += 10
        rooms.append(store.create_room("u1", f"Room {i:02d}"))
    for r in rooms:  # visit in creation order
        t[0] += 10
        assert store.record_visit("u1", r["id"])
    t[0] += 10
    store.record_visit("u1", rooms[2]["id"])  # an older room visited again jumps to the top

    expected = [rooms[2]["id"]] + [r["id"] for r in reversed(rooms[4:])][: HOME_RECENT_LIMIT - 1]
    assert len(expected) == 8
    assert _ids(store.home_view("u1")["recent"]) == expected

    store.db.close()
    again = Store(Database(path))  # a fresh process reads the same history
    assert _ids(again.home_view("u1")["recent"]) == expected


def test_record_visit_ignores_non_members_and_other_rooms():
    store, t = _store()
    mine = store.create_room("u1", "Mine")
    assert store.record_visit("u2", mine["id"]) is False
    assert store.record_visit("u1", "r_missing") is False
    assert store.home_view("u2")["total"] == 0
    assert store.home_view("u1")["has_visit_history"] is False


def test_cursor_reads_agent_traffic_and_polls_never_count_as_visits():
    store, t = _store()
    room = store.create_room("u1", "Busy room")
    store.set_status("u1", room["id"], "Claude", "working", "x")
    t[0] += 5
    msg = store.send("u1", room["id"], "from my agent", agent_name="Claude")
    store.mark_read("u1", room["id"], msg["id"] if "id" in msg else 0, "Claude")  # agent cursor
    store.mark_read("u1", room["id"], 0)  # a person token marking read
    store.after_for_person("u1", room["id"], 0)  # the live poll
    store.recent_for_person("u1", room["id"])  # reading advances the cursor, it is not a visit
    row = store.list_inbox("u1")[0]
    assert row["visited_at"] is None
    assert store.home_view("u1")["recent"] == []


# ---- needs you ----------------------------------------------------------------------------


def test_needs_you_has_every_mention_even_from_archived_and_session_rooms_and_is_not_capped():
    store, t = _store()
    ids = []
    for i in range(14):
        r = store.create_room("u1", f"Topic {i}")
        _share(store, r["id"])
        t[0] += 5
        store.send("u2", r["id"], f"@Dana question {i}?")
        ids.append(r["id"])
    sess = store.project_room("u1", SESSION_A)["room"]
    _share(store, sess["id"])
    t[0] += 5
    store.send("u2", sess["id"], "@Dana the migration needs your OK")
    store.set_room_archive("u1", ids[0], True)
    store.set_room_archive("u1", sess["id"], True)

    needs = store.home_view("u1")["needs_you"]
    assert set(_ids(needs)) == set(ids) | {sess["id"]}  # 15 rooms, none dropped
    by_id = {r["id"]: r for r in needs}
    assert by_id[ids[0]]["archived"] and by_id[sess["id"]]["archived"] and by_id[sess["id"]]["is_session"]
    assert by_id[ids[3]]["latest_mention"]["preview"] == "@Dana question 3?"
    # newest request first
    assert needs[0]["id"] == sess["id"]


def test_needs_you_includes_agent_requests_and_clears_once_read():
    store, t = _store()
    room = store.create_room("u1", "Deploy")
    _share(store, room["id"])
    t[0] += 10
    store.set_status("u1", room["id"], "Claude", "needs_you", "Approve the DNS change")
    t[0] += 10
    store.send("u2", room["id"], "@Dana also please look")
    needs = store.home_view("u1")["needs_you"]
    assert _ids(needs) == [room["id"]]
    assert needs[0]["needs_you_agents"][0]["note"] == "Approve the DNS change"
    assert needs[0]["unread_mentions"] == 1
    store.recent_for_person("u1", room["id"])
    still = store.home_view("u1")["needs_you"]  # the agent request remains until the agent clears it
    assert _ids(still) == [room["id"]] and still[0]["unread_mentions"] == 0


def test_someone_elses_mention_target_and_own_posts_do_not_need_you():
    store, t = _store()
    room = store.create_room("u1", "Chat")
    _share(store, room["id"])
    t[0] += 5
    store.send("u2", room["id"], "@Bob note to self")
    store.send("u1", room["id"], "@Dana note to self")
    assert store.home_view("u1")["needs_you"] == []


# ---- sections: favorites, dedupe, sessions -------------------------------------------------


def test_one_row_per_room_in_priority_order_and_favorites_cap():
    store, t = _store()
    pinned = []
    for i in range(7):
        t[0] += 10
        r = store.create_room("u1", f"Fav {i}")
        store.set_room_pin("u1", r["id"], True)
        store.record_visit("u1", r["id"])
        pinned.append(r)
    needy = store.create_room("u1", "Needy")
    _share(store, needy["id"])
    t[0] += 10
    store.send("u2", needy["id"], "@Dana ping")
    store.set_room_pin("u1", needy["id"], True)
    store.record_visit("u1", needy["id"])
    plain = store.create_room("u1", "Plain visited")
    t[0] += 10
    store.record_visit("u1", plain["id"])

    home = store.home_view("u1")
    assert _ids(home["needs_you"]) == [needy["id"]]
    assert len(home["favorites"]) == 5 and home["more_favorites"] == 2
    assert needy["id"] not in _ids(home["favorites"])
    shown = _ids(home["needs_you"]) + _ids(home["favorites"]) + _ids(home["recent"])
    assert len(shown) == len(set(shown))  # every room once
    # Favorites beyond the cap are counted (and linked to All rooms > Pinned); one that was also
    # opened recently still shows up in Recent rather than vanishing.
    hidden_favs = set(_ids(pinned)) - set(_ids(home["favorites"]))
    assert len(hidden_favs) == 2
    assert hidden_favs & set(_ids(home["recent"])) == {r["id"] for r in pinned[1:2]}
    assert plain["id"] in _ids(home["recent"])


def test_session_rooms_collapse_only_with_reliable_markers():
    assert is_agent_session_room(SESSION_A, SESSION_A)
    assert not is_agent_session_room(SESSION_A, None)  # a person's room that looks like a session
    assert not is_agent_session_room(SESSION_A, "other-key")
    assert not is_agent_session_room("t3-code", "t3-code")  # a real project named t3-code
    assert not is_agent_session_room("t3-3f9a1c2e-8d4b7a6e5c1f0b9", "t3-3f9a1c2e-8d4b7a6e5c1f0b9")  # 15 hex
    assert not is_agent_session_room("T3-3F9A1C2E-8D4B7A6E5C1F0B92", "t3-3f9a1c2e-8d4b7a6e5c1f0b92")
    assert not is_agent_session_room("t3-3f9a1c2e-8d4b7a6e5c1f0b92-v2", "t3-3f9a1c2e-8d4b7a6e5c1f0b92-v2")
    assert not is_agent_session_room("my t3-3f9a1c2e-8d4b7a6e5c1f0b92", None)

    store, t = _store()
    s1 = store.project_room("u1", SESSION_A)["room"]
    s2 = store.project_room("u1", SESSION_B)["room"]
    real = store.project_room("u1", "t3-code")["room"]
    lookalike = store.create_room("u1", "t3-aaaaaaaa-bbbbbbbbbbbbbbbb")  # hand-made, no project key
    for r in (s1, s2, real, lookalike):
        t[0] += 10
        store.record_visit("u1", r["id"])
    home = store.home_view("u1")
    assert set(_ids(home["sessions"])) == {s1["id"], s2["id"]}
    assert set(_ids(home["recent"])) == {real["id"], lookalike["id"]}  # never collapsed


def test_pinned_or_needy_session_rooms_are_not_hidden():
    store, t = _store()
    s1 = store.project_room("u1", SESSION_A)["room"]
    s2 = store.project_room("u1", SESSION_B)["room"]
    store.set_room_pin("u1", s1["id"], True)
    _share(store, s2["id"])
    t[0] += 5
    store.send("u2", s2["id"], "@Dana hold or go?")
    home = store.home_view("u1")
    assert _ids(home["favorites"]) == [s1["id"]]
    assert _ids(home["needs_you"]) == [s2["id"]]
    assert home["sessions"] == []


# ---- personal archive ---------------------------------------------------------------------


def test_archive_is_personal_reversible_searchable_and_keeps_agent_access():
    store, t = _store()
    room = store.create_room("u1", "Quarterly planning")
    _share(store, room["id"])
    store.set_status("u1", room["id"], "Claude", "working", "drafting")
    agents_before = store.db.all("SELECT * FROM room_agents WHERE room_id = ?", (room["id"],))
    members_before = store.db.all("SELECT user_id, role FROM members WHERE room_id = ?", (room["id"],))
    store.set_room_pin("u1", room["id"], True)
    store.record_visit("u1", room["id"])

    assert store.set_room_archive("u1", room["id"], True) is True
    inbox = store.list_inbox("u1")
    assert inbox[0]["archived"] is True
    default = filter_and_sort_inbox(inbox)
    assert default == []  # gone from the default All list
    assert _ids(filter_and_sort_inbox(inbox, q="quarter")) == [room["id"]]  # but searchable
    assert _ids(filter_and_sort_inbox(inbox, flt="archived")) == [room["id"]]
    assert filter_and_sort_inbox(inbox, flt="pinned") == []
    home = store.home_view("u1")
    assert home["favorites"] == [] and home["recent"] == [] and home["archived_count"] == 1

    # Nothing shared changed: the other member, the agent and the room's messages are untouched.
    assert store.db.all("SELECT user_id, role FROM members WHERE room_id = ?", (room["id"],)) == members_before
    assert store.db.all("SELECT * FROM room_agents WHERE room_id = ?", (room["id"],)) == agents_before
    assert store.send("u1", room["id"], "agent still posts", agent_name="Claude")
    assert store.room("u1", room["id"])["id"] == room["id"]  # still a member, can still open it

    assert store.set_room_archive("u1", room["id"], False) is False
    restored = store.list_inbox("u1")
    assert _ids(filter_and_sort_inbox(restored)) == [room["id"]]
    back = store.home_view("u1")
    assert _ids(back["favorites"]) == [room["id"]]  # pin and visit survived the round trip
    assert restored[0]["archived"] is False


def test_archive_and_visits_are_isolated_between_people():
    store, t = _store()
    room = store.create_room("u1", "Shared")
    _share(store, room["id"])
    store.set_room_archive("u1", room["id"], True)
    store.record_visit("u1", room["id"])
    store.set_room_pin("u1", room["id"], True)

    bob = store.home_view("u2")
    assert bob["archived_count"] == 0
    assert bob["recent"] == [] and bob["favorites"] == [] and bob["has_visit_history"] is False
    assert store.list_inbox("u2")[0]["archived"] is False

    store.set_room_archive("u2", room["id"], True)
    store.set_room_archive("u1", room["id"], False)
    assert store.list_inbox("u1")[0]["archived"] is False
    assert store.list_inbox("u2")[0]["archived"] is True


def test_non_members_cannot_archive_and_archived_mentions_return_to_needs_you_filter():
    from rooms.store import NotFound

    store, t = _store()
    room = store.create_room("u1", "Private")
    with pytest.raises(NotFound):
        store.set_room_archive("u2", room["id"], True)
    with pytest.raises(NotFound):
        store.toggle_room_archive("u2", room["id"])

    _share(store, room["id"])
    store.set_room_archive("u1", room["id"], True)
    t[0] += 5
    store.send("u2", room["id"], "@Dana ping")
    inbox = store.list_inbox("u1")
    assert _ids(filter_and_sort_inbox(inbox, flt="needs_you")) == [room["id"]]
    assert filter_and_sort_inbox(inbox, flt="unread") == []
    assert store.toggle_room_archive("u1", room["id"]) is False
    assert store.toggle_room_archive("u1", room["id"]) is True


def test_target_home_is_eight_to_twelve_rows_for_a_normal_day():
    store, t = _store()
    for i in range(40):
        t[0] += 10
        store.create_room("u1", f"Room {i}")
    for i in range(6):
        store.project_room("u1", f"t3-{i:08x}-{i:016x}")
    rooms = store.list_inbox("u1")
    for r in [r for r in rooms if not r["is_session"]][:12]:
        t[0] += 10
        store.record_visit("u1", r["id"])
    for i in range(3):
        extra = store.create_room("u1", f"Asked {i}")
        _share(store, extra["id"])
        t[0] += 10
        store.send("u2", extra["id"], "@Dana please decide")
    home = store.home_view("u1")
    rows = len(home["needs_you"]) + len(home["favorites"]) + len(home["recent"])
    assert 8 <= rows <= 12
    assert len(home["needs_you"]) == 3 and len(home["recent"]) == 8
    assert len(home["sessions"]) >= 1  # the rest of the sessions sit collapsed, not in the rows


def test_build_home_is_pure_and_empty_safe():
    assert build_home([])["total"] == 0
    assert build_home([])["recent"] == []


# ---- web: end to end ----------------------------------------------------------------------


@pytest.fixture
def home_live(tmp_path: Path):
    port = _free_port()
    url = f"http://127.0.0.1:{port}"
    settings = Settings(
        auth_mode="dev",
        base_url=url,
        db_path=str(tmp_path / "home.db"),
        dev_tokens={tok: user for tok, user in USERS.values()},
        cookie_secure=False,
        log_level="WARNING",
    )
    with run_live(settings, port) as server:
        yield server


def _home_rows(html: str) -> list[str]:
    assert 'id="panel-all"' not in html  # only the active panel is rendered
    panel = html.split('id="panel-home"', 1)[1]
    return re.findall(r'<li class="home-row[^"]*" data-room="([^"]+)"', panel)


def _all_rows(html: str) -> list[str]:
    out = []
    for m in re.finditer(r'<li class="inbox-row[^"]*"([^>]*)>', html):
        if re.search(r"\bhidden\b", m.group(1)):
            continue
        out.append(re.search(r'data-room="([^"]+)"', m.group(1)).group(1))
    return out


async def test_web_home_default_all_tab_and_first_use_message(home_live: Live):
    live = home_live
    room = await make_room(live, "alice", name="Alpha planning")
    alice = live.web("alice")
    html = alice.get("/rooms").text
    assert 'id="panel-home" aria-label="Home">' in html  # Home is the default tab
    assert 'id="panel-all"' not in html and 'id="inbox-items"' not in html  # no hidden duplicate
    assert 'id="inbox-count"></span>' in html  # no "N of M" counter belongs to Home
    assert "this starts empty and fills in as you go" in html  # honest first use
    assert _home_rows(html) == []
    assert "All clear" in html
    assert "Pin the rooms you use every day" in html
    # existing All-rooms behavior is still addressable, and implied by its old query params
    assert room in _all_rows(alice.get("/rooms?tab=all").text)
    legacy = alice.get("/rooms?filter=unread&view=grid").text
    assert 'id="panel-all" aria-label="All rooms">' in legacy and 'data-view="grid"' in legacy
    assert 'id="panel-home"' not in legacy


async def test_web_visits_only_from_human_navigation(home_live: Live):
    live = home_live
    room = await make_room(live, "alice", name="Visit me")
    alice = live.web("alice")

    def visited() -> int | None:
        return live.sql("SELECT visited_at FROM members WHERE room_id = ? AND user_id = ?", (room, live.sub("alice")))[0][0]

    assert alice.get(f"/r/{room}").status_code == 200  # script client (python-httpx): bot noise
    assert visited() is None
    for headers in (
        {**BROWSER, "Sec-Purpose": "prefetch"},
        {**BROWSER, "Purpose": "prefetch"},
        {**BROWSER, "Sec-Fetch-Mode": "cors", "Sec-Fetch-Dest": "empty"},
        {"User-Agent": "Slackbot-LinkExpanding 1.0"},
        {"User-Agent": "Mozilla/5.0 (compatible; Googlebot/2.1)"},
        {"User-Agent": "Mozilla/5.0 HeadlessChrome/120"},
        {"User-Agent": "curl/8.5.0"},
    ):
        assert alice.get(f"/r/{room}", headers=headers).status_code == 200
        assert visited() is None, headers
    assert alice.get(f"/r/{room}/poll?after=0", headers=BROWSER, timeout=40).status_code == 200
    assert visited() is None  # live polls are not visits
    await live.call("alice", "send", room=room, agent="Claude", body="agent chatter")
    assert visited() is None  # agent traffic is not a visit

    assert alice.get(f"/r/{room}", headers=BROWSER).status_code == 200
    assert visited() is not None
    html = alice.get("/rooms", headers=BROWSER).text
    assert _home_rows(html) == [room]
    assert "Rooms you open will show up here" not in html


async def test_web_archive_restore_search_isolation_and_csrf(home_live: Live):
    live = home_live
    shared = await make_room(live, "alice", name="Roadmap sync")
    await add_member(live, shared, "alice", "bob")
    alice, bob = live.web("alice"), live.web("bob")
    alice.get(f"/r/{shared}", headers=BROWSER)
    bob.get(f"/r/{shared}", headers=BROWSER)

    assert alice.post(f"/r/{shared}/archive", csrf=False).status_code == 403
    assert alice.post(f"/r/{shared}/archive", {"archived": "1"}, headers={"Origin": "https://evil.example"}).status_code == 403
    assert live.web("carol").post(f"/r/{shared}/archive").status_code in (303, 401, 403, 404)
    carol_private = await make_room(live, "carol", name="Carol only")
    assert bob.post(f"/r/{carol_private}/archive").status_code == 404

    resp = alice.post(f"/r/{shared}/archive", {"archived": "1"}, headers={"Accept": "application/json"})
    assert resp.status_code == 200 and resp.json() == {"room_id": shared, "archived": True}

    a_home = alice.get("/rooms", headers=BROWSER).text
    assert _home_rows(a_home) == []
    assert "1 archived" in a_home
    assert shared not in _all_rows(alice.get("/rooms?tab=all").text)
    assert shared in _all_rows(alice.get("/rooms?tab=all&q=roadmap").text)  # search still finds it
    assert shared in _all_rows(alice.get("/rooms?tab=all&filter=archived").text)
    assert "Restore Roadmap sync" in alice.get("/rooms?tab=all&filter=archived").text
    # Bob is untouched
    assert _home_rows(bob.get("/rooms", headers=BROWSER).text) == [shared]
    assert shared in _all_rows(bob.get("/rooms?tab=all").text)

    redirect = alice.post(f"/r/{shared}/archive", {"archived": "0", "next": "/rooms?tab=all"})
    assert redirect.status_code == 303 and redirect.headers["location"] == "/rooms?tab=all"
    assert _home_rows(alice.get("/rooms", headers=BROWSER).text) == [shared]
    # an agent of Alice can still post to a room she archived
    alice.post(f"/r/{shared}/archive", {"archived": "1"})
    out = await live.call("alice", "send", room=shared, agent="Claude", body="still reachable")
    assert out is not None


async def test_web_archived_session_room_mention_stays_on_home(home_live: Live):
    live = home_live
    out = await live.call("alice", "project_room", key=SESSION_A)
    room = out["room"]["id"]
    await add_member(live, room, "alice", "bob")
    bob_msg = live.web("bob")
    assert bob_msg.post(f"/r/{room}/send", {"body": "@Alice migration drops a column, OK?"}).status_code == 303
    alice = live.web("alice")
    alice.post(f"/r/{room}/archive", {"archived": "1"})
    html = alice.get("/rooms", headers=BROWSER).text
    assert _home_rows(html) == [room]
    panel = html.split('id="panel-home"', 1)[1]
    assert "Needs you" in panel and "mentioned you" in panel and "migration drops a column" in panel
    assert "archived" in panel and "agent session" in panel and "Restore " in panel


async def test_web_home_escapes_names_and_has_accessible_structure(home_live: Live):
    live = home_live
    room = await make_room(live, "dave", name='<img src=x onerror=alert(1)> "room"')
    dave = live.web("dave")
    dave.get(f"/r/{room}", headers=BROWSER)
    dave.post(f"/r/{room}/pin", {"pinned": "1"})
    html = dave.get("/rooms", headers=BROWSER).text
    assert "<img src=x" not in html
    assert 'aria-labelledby="home-favorites-h"' in html and 'aria-label="Rooms view"' in html
    assert 'aria-current="page"' in html
    assert 'aria-label="Archive &lt;img' in html  # accessible name carries the room, escaped
    assert _home_rows(html) == [room]


async def test_web_tabs_are_plain_links_and_state_follows_the_url(home_live: Live):
    live = home_live
    room = await make_room(live, "erin", name="Pricing review")
    other = await make_room(live, "erin", name="Orbit infra")
    erin = live.web("erin")
    searched = erin.get("/rooms?tab=all&q=pricing", headers=BROWSER).text
    assert 'value="pricing"' in searched and "1 of 2" in searched
    assert _all_rows(searched) == [room]
    # Home is a separate server-rendered page: no leftover "1 of 2" counter or search state.
    home = erin.get("/rooms", headers=BROWSER).text
    assert "1 of 2" not in home and 'value="pricing"' not in home and 'id="inbox-items"' not in home
    assert re.search(r'<a href="/rooms" id="tab-home" aria-current="page">Home</a>', home)
    assert '<a href="/rooms?tab=all" id="tab-all">' in home  # plain native link, clean URL
    # A pin made on All rooms (JS fetch) shows on Home on the very next load, no cache in between.
    pin = erin.post(f"/r/{other}/pin", {"pinned": "1"}, headers={"Accept": "application/json"})
    assert pin.json()["pinned"] is True
    assert re.search(rf'id="home-favorites".*data-room="{other}"', erin.get("/rooms").text, re.S)
    # Row forms on All rooms send the person back to the same tab and query.
    allhtml = erin.get("/rooms?tab=all&q=orbit").text
    assert 'name="next" value="/rooms?tab=all&amp;q=orbit"' in allhtml
    # The page script reloads a back/forward-cache restore so old state never lingers.
    assert "ev.persisted" in home and "ev.persisted" in allhtml
    # And the inbox script only ships with All rooms.
    assert "rooms_inbox_view" in allhtml and "rooms_inbox_view" not in home


def test_same_second_visits_order_by_latest_visit_not_by_name():
    store, t = _store()
    a = store.create_room("u1", "Aardvark")
    z = store.create_room("u1", "Zebra")
    m = store.create_room("u1", "Mango")
    t[0] += 10  # the clock does not move between these visits
    for r in (z, a, m):
        store.record_visit("u1", r["id"])
    assert _ids(store.home_view("u1")["recent"]) == [m["id"], a["id"], z["id"]]
    store.record_visit("u1", z["id"])
    assert _ids(store.home_view("u1")["recent"])[0] == z["id"]


def test_mobile_home_rows_are_tight():
    from rooms import web

    css = web.DASH_CSS
    mobile = css[css.index("@media (max-width:640px)") :]
    assert "-webkit-line-clamp:2" in mobile  # previews limited to two lines
    assert ".home-hint{display:none}" in mobile  # section hints are desktop only
    assert 'placeholder="Search all rooms…"' in __import__("inspect").getsource(web)
