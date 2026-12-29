"""Web composer retries, confirmation and thread targets."""

import re
from urllib.parse import parse_qs, urlsplit

from conftest import Live, add_member, make_room


def composer_id(page: str) -> str:
    match = re.search(r'name="send_id" value="([a-f0-9]{32})"', page)
    assert match
    return match.group(1)


async def test_web_send_replay_and_deliberate_identical_messages(live: Live):
    room = await make_room(live, "frank", "Send retries")
    frank = live.web("frank")
    room_url = f"/r/{room}"
    send_url = f"{room_url}/send"
    payload = {"body": "Same message", "send_id": composer_id(frank.get(room_url).text)}

    first = frank.post(send_url, payload)
    replay = frank.post(send_url, payload)
    assert first.status_code == replay.status_code == 303
    receipt = first.headers["location"]
    assert replay.headers["location"] == receipt
    assert urlsplit(receipt).path == room_url
    assert parse_qs(urlsplit(receipt).query) == {"sent": [payload["send_id"]]}
    assert live.sql("SELECT body FROM messages WHERE room_id = ?", (room,)) == [("Same message",)]

    next_id = composer_id(frank.get(receipt).text)
    assert next_id != payload["send_id"]
    assert frank.post(send_url, {**payload, "send_id": next_id}).status_code == 303
    assert live.sql("SELECT body FROM messages WHERE room_id = ?", (room,)) == [
        ("Same message",), ("Same message",),
    ]


async def test_web_retry_is_scoped_to_sender_and_room(live: Live):
    room = await make_room(live, "frank", "First scope")
    other_room = await make_room(live, "frank", "Second scope")
    await add_member(live, room, "frank", "bob")
    frank = live.web("frank")
    bob = live.web("bob")
    send_id = composer_id(frank.get(f"/r/{room}").text)
    assert frank.post(f"/r/{room}/send", {"body": "Frank one", "send_id": send_id}).status_code == 303
    assert bob.post(f"/r/{room}/send", {"body": "Bob one", "send_id": send_id}).status_code == 303
    assert frank.post(f"/r/{other_room}/send", {"body": "Frank two", "send_id": send_id}).status_code == 303
    assert live.sql(
        "SELECT body FROM messages WHERE room_id IN (?, ?) ORDER BY id", (room, other_room)
    ) == [("Frank one",), ("Bob one",), ("Frank two",)]


async def test_failed_reply_has_no_receipt_and_can_be_retried(live: Live):
    room = await make_room(live, "frank", "Reply retry")
    frank = live.web("frank")
    send_url = f"/r/{room}/send"
    root = await live.call("frank", "send", room=room, agent="Scout", body="Thread root")
    child = await live.call(
        "frank", "send", room=room, agent="Scout", body="Thread reply", thread=root["id"]
    )
    page = frank.get(f"/r/{room}").text
    assert page.count(f'data-reply="{root["id"]}"') == 2
    payload = {"send_id": composer_id(page), "thread": child["id"], "body": ""}
    failed = frank.post(send_url, payload)
    assert failed.status_code == 400
    assert "location" not in failed.headers
    posted = frank.post(send_url, {**payload, "body": "Retried reply"})
    assert posted.status_code == 303
    assert live.sql(
        "SELECT body, thread_id FROM messages WHERE room_id = ? AND body = ?", (room, "Retried reply")
    ) == [("Retried reply", root["id"])]
