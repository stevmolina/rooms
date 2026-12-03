"""ALLOWED_EMAIL_DOMAINS: only company accounts may sign in."""

from __future__ import annotations

import logging

import httpx
import pytest
from conftest import _free_port, run_live
from fastmcp import Client
from fastmcp.client.auth import BearerAuth
from test_wake_and_auth import _jwt_setup
from test_workos_mode import (  # noqa: F401  (workos is a fixture)
    BASE,
    _start_login,
    workos,
)

from rooms.auth import DomainGuardVerifier
from rooms.config import DevUser, Settings, parse_allowed_domains

DEV = {
    "tok-ana": DevUser("user_ana", "ana@resorsi.com", "Ana"),
    "tok-ben": DevUser("user_ben", "Ben@Resorsi.com", "Ben"),
    "tok-eve": DevUser("user_eve", "eve@evil-resorsi.com", "Eve"),
    "tok-sub": DevUser("user_sub", "sub@mail.resorsi.com", "Sub"),
    "tok-long": DevUser("user_long", "long@resorsi.com.evil.io", "Long"),
}


def test_parse_domains():
    assert parse_allowed_domains(None) == ()
    assert parse_allowed_domains("  ") == ()
    assert parse_allowed_domains("resorsi.com") == ("resorsi.com",)
    assert parse_allowed_domains(" Resorsi.com , @onpaice.com,, resorsi.com ") == ("resorsi.com", "onpaice.com")
    for bad in ("resorsi", "a b.com", "x@y.com", "resorsi.com,foo", ".com", "resorsi.com."):
        with pytest.raises(SystemExit, match="ALLOWED_EMAIL_DOMAINS"):
            parse_allowed_domains(bad)


def test_from_env(monkeypatch):
    monkeypatch.setenv("AUTH_MODE", "dev")
    monkeypatch.setenv("DEV_TOKENS", "t:s:a@resorsi.com:A")
    monkeypatch.setenv("ALLOWED_EMAIL_DOMAINS", "resorsi.com, @onpaice.com")
    assert Settings.from_env().allowed_email_domains == ("resorsi.com", "onpaice.com")
    monkeypatch.setenv("ALLOWED_EMAIL_DOMAINS", "nope")
    with pytest.raises(SystemExit):
        Settings.from_env()


def test_email_allowed_is_exact():
    s = Settings(allowed_email_domains=("resorsi.com", "onpaice.com"))
    for ok in ("a@resorsi.com", "A@RESORSI.COM", " a@onpaice.com ", "x@y@resorsi.com"):
        assert s.email_allowed(ok), ok
    for bad in (
        "a@evil-resorsi.com",
        "a@resorsi.com.evil.io",
        "a@mail.resorsi.com",
        "a@xresorsi.com",
        "resorsi.com",
        "",
        None,
    ):
        assert not s.email_allowed(bad), bad
    assert Settings().email_allowed("anyone@anywhere.org")
    assert Settings().email_allowed("")


@pytest.fixture(scope="module")
def restricted(tmp_path_factory):
    port = _free_port()
    settings = Settings(
        auth_mode="dev",
        base_url=f"http://127.0.0.1:{port}",
        db_path=str(tmp_path_factory.mktemp("db") / "rooms.db"),
        dev_tokens=DEV,
        cookie_secure=False,
        log_level="WARNING",
        allowed_email_domains=("resorsi.com",),
    )
    with run_live(settings, port) as server:
        yield server


def _rest(live, token):
    return httpx.Client(base_url=live.url + "/api/v1", headers={"Authorization": f"Bearer {token}"})


def _mcp_list(live, token):
    return httpx.post(
        live.url + "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json, text/event-stream",
        },
    )


async def test_bearer_rest_and_mcp(restricted, caplog):
    live = restricted
    caplog.set_level(logging.INFO)
    for tok in ("tok-ana", "tok-ben"):
        assert _rest(live, tok).get("/rooms").status_code == 200
        async with Client(f"{live.url}/mcp", auth=BearerAuth(tok)) as client:
            assert await client.list_tools()
    for tok in ("tok-eve", "tok-sub", "tok-long"):
        assert _rest(live, tok).get("/rooms").status_code == 401
        assert _mcp_list(live, tok).status_code == 401
    assert "denied email domain" in caplog.text
    assert "evil" not in caplog.text
    assert live.sql("SELECT id FROM users WHERE id IN ('user_eve', 'user_sub', 'user_long')") == []


async def test_workos_user_blocked_on_rest(restricted, monkeypatch):
    live = restricted
    _keys, _inner, verifier, _calls = _jwt_setup()  # a WorkOS user at example.com
    monkeypatch.setattr(live.app, "user_verifier", verifier)
    from test_wake_and_auth import AUD, ISS

    token = _keys.create_token(subject="user_01", issuer=ISS, audience=AUD)
    assert _rest(live, token).get("/rooms").status_code == 401
    assert live.sql("SELECT id FROM users WHERE id = 'user_01'") == []


async def test_guard_verifier():
    _keys, _inner, verifier, _calls = _jwt_setup()  # email ana@example.com
    from test_wake_and_auth import AUD, ISS

    token = _keys.create_token(subject="user_01", issuer=ISS, audience=AUD)
    allowed = DomainGuardVerifier(verifier, Settings(allowed_email_domains=("example.com",)))
    assert await allowed.verify_token(token) is not None
    blocked = DomainGuardVerifier(verifier, Settings(allowed_email_domains=("resorsi.com",)))
    assert await blocked.verify_token(token) is None


def test_web_dev_login(restricted):
    live = restricted
    ok = httpx.Client(base_url=live.url, follow_redirects=False)
    assert ok.get("/dev/login", params={"token": "tok-ana"}).status_code == 303
    assert ok.get("/rooms").status_code == 200
    bad = httpx.Client(base_url=live.url, follow_redirects=False)
    r = bad.get("/dev/login", params={"token": "tok-eve"})
    assert r.status_code == 403 and "Account not allowed" in r.text and "resorsi.com" in r.text
    assert live.sql("SELECT id FROM users WHERE id = 'user_eve'") == []


def test_existing_user_blocked_at_use_time(restricted):
    """A person who signed up before the limit was set: sessions and tokens stop working."""
    live = restricted
    store = live.app.store
    store.upsert_user("user_old", "old@evil.io", "Old")
    machine, _ = store.create_machine_token("user_old", "laptop")
    assert _rest(live, machine).get("/rooms").status_code == 401
    cookie, _csrf = store.create_session("user_old")
    web = httpx.Client(base_url=live.url, follow_redirects=False, cookies={"rooms_session": cookie})
    r = web.get("/rooms")
    assert r.status_code in (303, 401) and "Your rooms" not in r.text
    # The same machine token path works for an allowed person.
    store.upsert_user("user_ana", "ana@resorsi.com", "Ana")
    ok, _ = store.create_machine_token("user_ana", "laptop")
    assert _rest(live, ok).get("/rooms").status_code == 200


async def test_callback_rejects_out_of_domain(workos, caplog):  # noqa: F811
    client, replies, sent, app = workos
    object.__setattr__(app.settings, "allowed_email_domains", ("resorsi.com",))
    caplog.set_level(logging.INFO)
    state = await _start_login(client, "/")
    replies.append(
        httpx.Response(200, json={"user": {"id": "user_x", "email": "x@gmail.com", "email_verified": True}})
    )
    r = await client.get("/auth/callback", params={"code": "c", "state": state})
    assert r.status_code == 403
    assert "Account not allowed" in r.text and "resorsi.com" in r.text
    assert "set-cookie" not in r.headers or "rooms_session=" not in r.headers["set-cookie"].split(";")[0]
    assert app.store.get_user("user_x") is None
    assert "x@gmail.com" not in caplog.text

    state = await _start_login(client, "/")
    replies.append(
        httpx.Response(
            200, json={"user": {"id": "user_y", "email": "Y@Resorsi.com", "email_verified": True, "first_name": "Yan"}}
        )
    )
    r = await client.get("/auth/callback", params={"code": "c", "state": state})
    assert r.status_code == 303
    assert app.store.get_user("user_y")["email"] == "y@resorsi.com"


def test_unset_keeps_today(live):
    assert live.app.settings.allowed_email_domains == ()
    assert _rest(live, live.token("alice")).get("/rooms").status_code == 200
    assert live.web("alice").get("/rooms").status_code == 200
