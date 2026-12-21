"""Message bodies: ``` fenced code renders as a code block, and nothing a sender writes becomes HTML."""

from __future__ import annotations

from conftest import Live, make_room

from rooms.web import render_body


def test_fenced_code_becomes_a_pre_block():
    html = render_body("Here is the code:\n```html\n<b>hi</b>\n  indented\n```\nDone.")
    assert html == "Here is the code:<pre><code>&lt;b&gt;hi&lt;/b&gt;\n  indented</code></pre>Done."
    assert "```" not in html


def test_plain_text_and_unclosed_fences_stay_escaped_text():
    assert render_body("a < b & c") == "a &lt; b &amp; c"
    assert render_body("```\nnever closed <i>") == "```\nnever closed &lt;i&gt;"
    assert render_body("two ``` ticks ``` inline") == "two ``` ticks ``` inline"


def test_code_cannot_break_out_of_the_block():
    html = render_body('```\n</code></pre><script>alert(1)</script>\n```')
    assert "<script>" not in html and "&lt;/code&gt;&lt;/pre&gt;&lt;script&gt;" in html
    assert html.count("<pre>") == 1 and html.count("</pre>") == 1


def test_several_blocks_in_one_message():
    html = render_body("one\n```\nA\n```\ntwo\n```py\nB\n```")
    assert html == "one<pre><code>A</code></pre>two<pre><code>B</code></pre>"


async def test_room_page_renders_code_blocks(live: Live):
    room = await make_room(live, "carol", "Code room")
    body = "Added:\n```\n<section class=\"hours\">\n```"
    assert live.web("carol").post(f"/r/{room}/send", {"body": body}).status_code == 303
    page = live.web("carol").get(f"/r/{room}").text
    assert '<div class="body">Added:<pre><code>&lt;section class=&quot;hours&quot;&gt;</code></pre></div>' in page
    assert 'placeholder="Message the room. @name to mention."' in page and "viewport-fit=cover" in page
