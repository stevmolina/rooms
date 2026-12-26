"""Chat keeps the pause status and action in sync across members."""

from __future__ import annotations

from conftest import Live, add_member, make_room


async def test_chat_pause_and_resume_state_from_another_member(live: Live):
    room = await make_room(live, "alice", "Pause controls")
    await add_member(live, room, "alice", "bob")
    root = f"/r/{room}"
    alice, bob = live.web("alice"), live.web("bob")

    before = bob.get(root).text
    assert 'id="pause-status" hidden' in before
    assert f'id="pause-form" method="post" action="{root}/pause"' in before

    assert alice.post(root + "/pause").status_code == 303
    paused = bob.get(root + "/poll?after=0").json()
    assert paused["paused"] is True
    assert paused["paused_reason"] == "paused by Alice"
    pause_event = paused["messages"][0]
    assert pause_event["event"]["type"] == "paused"

    page = bob.get(root).text
    assert 'id="pause-reason">paused by Alice</span>' in page
    assert f'id="pause-form" method="post" action="{root}/resume"' in page

    assert alice.post(root + "/resume").status_code == 303
    running = bob.get(root + f"/poll?after={pause_event['id']}").json()
    assert running["paused"] is False
    assert running["paused_reason"] is None
    assert [message["event"]["type"] for message in running["messages"]] == ["resumed"]


async def test_redundant_pause_preserves_original_actor_and_event(live: Live):
    room = await make_room(live, "alice", "Original pause")
    await add_member(live, room, "alice", "bob")
    root = f"/r/{room}"
    alice, bob = live.web("alice"), live.web("bob")

    assert alice.post(root + "/pause").status_code == 303
    first = bob.get(root + "/poll?after=0").json()
    assert first["paused_reason"] == "paused by Alice"

    assert bob.post(root + "/pause").status_code == 303
    assert bob.get(root + "/poll?after=0").json() == first
