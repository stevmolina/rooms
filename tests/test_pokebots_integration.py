"""Verify Pokebots RS256 integration tokens on /api/v1 and /mcp alongside WorkOS."""

from __future__ import annotations

import time

import httpx
import jwt
from conftest import _free_port, run_live
from fastmcp import Client
from fastmcp.client.auth import BearerAuth
from fastmcp.server.auth.providers.jwt import RSAKeyPair
from test_wake_and_auth import AUD, ISS, _jwt_setup

from rooms import auth
from rooms.config import Settings


async def test_pokebots_rest_and_mcp(tmp_path, monkeypatch):
    integration_keys = RSAKeyPair.generate()
    workos_keys, _, workos, _ = _jwt_setup()
    deleted = False

    def lookup(request: httpx.Request) -> httpx.Response:
        if deleted:
            return httpx.Response(404)
        return httpx.Response(
            200,
            json={"id": "user_01", "email": "ana@example.com", "email_verified": True},
        )

    workos.transport = httpx.MockTransport(lookup)
    monkeypatch.setattr(auth, "legacy_user_verifier", lambda _: workos)
    port = _free_port()
    settings = Settings(
        base_url=f"http://127.0.0.1:{port}",
        authkit_domain=ISS,
        db_path=str(tmp_path / "rooms.db"),
        pokebots_integration_public_key=integration_keys.public_key.replace("\n", "\\n"),
    )
    now = int(time.time())
    issuer = "urn:pokebots:integrations"
    subject = "pokebots:account_1"

    def token(**overrides):
        claims = {
            "iss": issuer,
            "aud": "rooms",
            "sub": subject,
            "iat": now,
            "exp": now + 120,
            "scope": "integration:use",
            "email": "ana@example.com",
        }
        claims.update(overrides)
        return jwt.encode(
            claims, integration_keys.private_key.get_secret_value(), algorithm="RS256"
        )

    with run_live(settings, port) as live:
        async with httpx.AsyncClient(base_url=live.url + "/api/v1") as rest:
            workos_token = workos_keys.create_token(subject="user_01", issuer=ISS, audience=AUD)
            rest.headers["Authorization"] = f"Bearer {workos_token}"
            legacy = await rest.post("/rooms", json={"name": "Legacy room"})
            assert legacy.status_code == 200
            legacy_id = legacy.json()["room"]["id"]

            native_token = token()
            rest.headers["Authorization"] = f"Bearer {native_token}"
            native = await rest.post("/rooms", json={"name": "Native room"})
            assert native.status_code == 200
            native_id = native.json()["room"]["id"]
            assert (await rest.get(f"/rooms/{native_id}")).status_code == 200
            assert (await rest.get(f"/rooms/{legacy_id}")).status_code == 404
            assert live.app.store.get_user(subject)["email"] == ""

            async with Client(live.url + "/mcp", auth=BearerAuth(native_token)) as mcp:
                listing = await mcp.call_tool("rooms_list")
                assert [room["id"] for room in listing.structured_content["rooms"]] == [native_id]

            linked = token(linked_workos_sub="user_01", linked_workos_iss=ISS)
            rest.headers["Authorization"] = f"Bearer {linked}"
            assert (await rest.get(f"/rooms/{legacy_id}")).status_code == 200
            assert (await rest.get(f"/rooms/{native_id}")).status_code == 404
            async with Client(live.url + "/mcp", auth=BearerAuth(linked)) as mcp:
                listing = await mcp.call_tool("rooms_list")
                assert [room["id"] for room in listing.structured_content["rooms"]] == [legacy_id]

            for bad in [
                token(aud="other"),
                token(aud=["rooms"]),
                token(iss="other"),
                token(sub="user_01"),
                token(iat=True),
                token(iat=now + 60),
                token(exp=str(now + 120)),
                token(exp=now + 301),
                token(exp=now),
                token(scope="integration:use extra"),
                token(linked_workos_sub="user_bad-id"),
                token(linked_workos_sub="user_01", linked_workos_iss="https://other.example"),
                jwt.encode({"iss": issuer}, "test-key" * 5, algorithm="HS256"),
            ]:
                rest.headers["Authorization"] = f"Bearer {bad}"
                assert (await rest.get("/rooms")).status_code == 401

            deleted = True
            rest.headers["Authorization"] = f"Bearer {linked}"
            assert (await rest.get(f"/rooms/{legacy_id}")).status_code == 401


async def test_pokebots_verified_email_linking_and_cors(tmp_path, monkeypatch):
    integration_keys = RSAKeyPair.generate()
    workos_keys, _, workos, _ = _jwt_setup()

    workos_users: dict[str, dict[str, object]] = {
        "user_01EXISTING": {
            "id": "user_01EXISTING",
            "email": "existing@example.com",
            "first_name": "Elena",
            "last_name": "Vega",
            "email_verified": True,
        },
        "user_01PLACEHOLDER": {
            "id": "user_01PLACEHOLDER",
            "email": "placeholder@example.com",
            "first_name": "Marco",
            "email_verified": True,
        },
        "user_01ACTIVE": {
            "id": "user_01ACTIVE",
            "email": "active@example.com",
            "first_name": "Nora",
            "email_verified": True,
        },
    }

    def lookup(request: httpx.Request) -> httpx.Response:
        uid = request.url.path.rsplit("/", 1)[-1]
        u = workos_users.get(uid)
        return httpx.Response(200, json=u) if u else httpx.Response(404)

    workos.transport = httpx.MockTransport(lookup)
    monkeypatch.setattr(auth, "legacy_user_verifier", lambda _: workos)
    port = _free_port()
    settings = Settings(
        base_url=f"http://127.0.0.1:{port}",
        authkit_domain=ISS,
        db_path=str(tmp_path / "rooms.db"),
        pokebots_integration_public_key=integration_keys.public_key.replace("\n", "\\n"),
        cors_origins=("https://app.pokebots.xyz",),
    )
    now = int(time.time())

    def pb_token(sub: str, **extra):
        claims = {
            "iss": "urn:pokebots:integrations",
            "aud": "rooms",
            "sub": sub,
            "iat": now,
            "exp": now + 120,
            "scope": "integration:use",
        }
        claims.update(extra)
        return jwt.encode(
            claims, integration_keys.private_key.get_secret_value(), algorithm="RS256"
        )

    with run_live(settings, port) as live:
        async with httpx.AsyncClient(base_url=live.url + "/api/v1") as rest:
            # 1. Pre-existing WorkOS user creates a room
            w_existing = workos_keys.create_token(
                subject="user_01EXISTING", issuer=ISS, audience=AUD
            )
            r = await rest.post(
                "/rooms",
                headers={"Authorization": f"Bearer {w_existing}"},
                json={"name": "Elena WorkOS Room"},
            )
            assert r.status_code == 200
            existing_room_id = r.json()["room"]["id"]

            # 2. Unverified email claims NEVER attach (missing, False, "true", 1)
            for idx, bad_verified in enumerate(
                [
                    {"email": "existing@example.com"},
                    {"email": "existing@example.com", "email_verified": False},
                    {"email": "existing@example.com", "email_verified": "true"},
                    {"email": "existing@example.com", "email_verified": 1},
                ]
            ):
                tok = pb_token(f"pokebots:unverified_{idx}", **bad_verified)
                me = await rest.get("/me", headers={"Authorization": f"Bearer {tok}"})
                assert me.status_code == 200
                assert me.json()["user"]["id"] == f"pokebots:unverified_{idx}"
                assert me.json()["user"]["email"] == ""
                assert (
                    await rest.get(
                        f"/rooms/{existing_room_id}",
                        headers={"Authorization": f"Bearer {tok}"},
                    )
                ).status_code == 404

            # 3. Malformed email with email_verified=True or invalid profile/contradictions -> 401
            for bad in [
                pb_token("pokebots:bad1", email="not-an-email", email_verified=True),
                pb_token("pokebots:bad2", email="", email_verified=True),
                pb_token("pokebots:bad3", email=123, email_verified=True),
                pb_token("pokebots:bad4", profile="other"),
                pb_token(
                    "pokebots:bad5",
                    profile="native",
                    linked_workos_sub="user_01EXISTING",
                    linked_workos_iss=ISS,
                ),
            ]:
                assert (
                    await rest.get("/me", headers={"Authorization": f"Bearer {bad}"})
                ).status_code == 401

            # 4. Verified email attaches pokebots:acct_elena -> user_01EXISTING (case-insensitive)
            elena_pb = pb_token(
                "pokebots:acct_elena",
                email="  EXISTING@Example.COM ",
                email_verified=True,
                name="Different Name",
            )
            me = await rest.get("/me", headers={"Authorization": f"Bearer {elena_pb}"})
            assert me.status_code == 200
            assert me.json()["user"]["id"] == "user_01EXISTING"
            assert me.json()["user"]["name"] == "Elena Vega"  # original WorkOS name preserved
            assert (
                await rest.get(
                    f"/rooms/{existing_room_id}",
                    headers={"Authorization": f"Bearer {elena_pb}"},
                )
            ).status_code == 200

            # 5. profile="native" bypasses link and stays isolated in pokebots:acct_elena
            elena_native = pb_token(
                "pokebots:acct_elena",
                email="existing@example.com",
                email_verified=True,
                profile="native",
                name="Elena Native",
            )
            me_native = await rest.get("/me", headers={"Authorization": f"Bearer {elena_native}"})
            assert me_native.status_code == 200
            assert me_native.json()["user"]["id"] == "pokebots:acct_elena"
            assert (
                await rest.get(
                    f"/rooms/{existing_room_id}",
                    headers={"Authorization": f"Bearer {elena_native}"},
                )
            ).status_code == 404

            # 6. Second Pokebots account with same verified email CANNOT attach to already-linked user
            second_pb = pb_token(
                "pokebots:acct_second",
                email="existing@example.com",
                email_verified=True,
                name="Second",
            )
            me_second = await rest.get("/me", headers={"Authorization": f"Bearer {second_pb}"})
            assert me_second.status_code == 200
            assert me_second.json()["user"]["id"] == "pokebots:acct_second"
            assert (
                await rest.get(
                    f"/rooms/{existing_room_id}",
                    headers={"Authorization": f"Bearer {second_pb}"},
                )
            ).status_code == 404

            # 7. Fresh Pokebots user with verified email creates pokebots:<id> user with email + name
            fresh_pb = pb_token(
                "pokebots:acct_brand_new",
                email="fresh@example.com",
                email_verified=True,
                name="Fresh User",
            )
            me_fresh = await rest.get("/me", headers={"Authorization": f"Bearer {fresh_pb}"})
            assert me_fresh.status_code == 200
            assert me_fresh.json()["user"]["id"] == "pokebots:acct_brand_new"
            assert me_fresh.json()["user"]["email"] == "fresh@example.com"
            assert me_fresh.json()["user"]["name"] == "Fresh User"

            # 8. Empty placeholder pokebots user upgrades cleanly to existing WorkOS user
            w_placeholder = workos_keys.create_token(
                subject="user_01PLACEHOLDER", issuer=ISS, audience=AUD
            )
            r_ph = await rest.post(
                "/rooms",
                headers={"Authorization": f"Bearer {w_placeholder}"},
                json={"name": "Marco Room"},
            )
            marco_room = r_ph.json()["room"]["id"]
            # Visit earlier with no email (creates empty placeholder row with 0 rooms)
            ph_old = pb_token("pokebots:acct_marco")
            assert (
                await rest.get("/rooms", headers={"Authorization": f"Bearer {ph_old}"})
            ).status_code == 200
            assert live.app.store.get_user("pokebots:acct_marco") is not None
            # Now arrive with verified email -> attaches and cleans up placeholder
            ph_new = pb_token(
                "pokebots:acct_marco",
                email="placeholder@example.com",
                email_verified=True,
                name="Marco",
            )
            assert (
                await rest.get(
                    f"/rooms/{marco_room}",
                    headers={"Authorization": f"Bearer {ph_new}"},
                )
            ).status_code == 200
            assert live.app.store.get_user("pokebots:acct_marco") is None

            # 9. Active Pokebots user with own room stays isolated (never jumps to WorkOS row)
            active_old = pb_token("pokebots:acct_nora")
            r_own = await rest.post(
                "/rooms",
                headers={"Authorization": f"Bearer {active_old}"},
                json={"name": "Nora Native Room"},
            )
            nora_native_room = r_own.json()["room"]["id"]
            w_active = workos_keys.create_token(
                subject="user_01ACTIVE", issuer=ISS, audience=AUD
            )
            r_w_active = await rest.post(
                "/rooms",
                headers={"Authorization": f"Bearer {w_active}"},
                json={"name": "Nora WorkOS Room"},
            )
            nora_workos_room = r_w_active.json()["room"]["id"]
            active_new = pb_token(
                "pokebots:acct_nora",
                email="active@example.com",
                email_verified=True,
                name="Nora",
            )
            assert (
                await rest.get(
                    f"/rooms/{nora_native_room}",
                    headers={"Authorization": f"Bearer {active_new}"},
                )
            ).status_code == 200
            assert (
                await rest.get(
                    f"/rooms/{nora_workos_room}",
                    headers={"Authorization": f"Bearer {active_new}"},
                )
            ).status_code == 404

            # 10. Ambiguous duplicate email in users fails closed (does not attach)
            live.app.store.upsert_user("user_dup_1", "dup@example.com", "Dup One")
            live.app.store.upsert_user("user_dup_2", "dup@example.com", "Dup Two")
            dup_tok = pb_token("pokebots:acct_dup", email="dup@example.com", email_verified=True)
            me_dup = await rest.get("/me", headers={"Authorization": f"Bearer {dup_tok}"})
            assert me_dup.status_code == 200
            assert me_dup.json()["user"]["id"] == "pokebots:acct_dup"

            # 11. /api/v1 CORS preflight and response headers
            ok_opt = await rest.options(
                "/rooms",
                headers={
                    "Origin": "https://app.pokebots.xyz",
                    "Access-Control-Request-Method": "GET",
                    "Access-Control-Request-Headers": "Authorization",
                },
            )
            assert ok_opt.status_code == 204
            assert ok_opt.headers["access-control-allow-origin"] == "https://app.pokebots.xyz"
            assert "access-control-allow-credentials" not in ok_opt.headers
            assert "Origin" in ok_opt.headers["vary"]

            bad_opt = await rest.options(
                "/rooms",
                headers={"Origin": "https://evil.example"},
            )
            assert bad_opt.status_code == 403
            assert "access-control-allow-origin" not in bad_opt.headers

            ok_get = await rest.get(
                "/me",
                headers={
                    "Authorization": f"Bearer {fresh_pb}",
                    "Origin": "https://app.pokebots.xyz",
                },
            )
            assert ok_get.status_code == 200
            assert ok_get.headers["access-control-allow-origin"] == "https://app.pokebots.xyz"
            assert "access-control-allow-credentials" not in ok_get.headers

            bad_get = await rest.get(
                "/me",
                headers={
                    "Authorization": f"Bearer {fresh_pb}",
                    "Origin": "https://evil.example",
                },
            )
            assert bad_get.status_code == 200
            assert "access-control-allow-origin" not in bad_get.headers

            # 12. Negative/zero TTL (exp <= iat within clock skew) is rejected
            now_int = int(time.time())
            bad_ttl = pb_token("pokebots:bad_ttl", iat=now_int + 4, exp=now_int + 2)
            assert (
                await rest.get("/me", headers={"Authorization": f"Bearer {bad_ttl}"})
            ).status_code == 401

            # 13. GET /me?agent=Probe does not create a non-default agent row
            probe_pb = pb_token("pokebots:acct_probe")
            r_probe = await rest.get(
                "/me?agent=Probe", headers={"Authorization": f"Bearer {probe_pb}"}
            )
            assert r_probe.status_code == 200
            assert (
                live.app.store.db.all(
                    "SELECT name FROM agents WHERE user_id = ?", ("pokebots:acct_probe",)
                )
                == []
            )

            # 14. linked_workos_sub conflicting with existing pokebots_links is rejected (401)
            conflict_tok = pb_token(
                "pokebots:acct_elena",
                linked_workos_sub="user_01ACTIVE",
                linked_workos_iss=ISS,
            )
            assert (
                await rest.get("/me", headers={"Authorization": f"Bearer {conflict_tok}"})
            ).status_code == 401

            # 15. Stale local email does NOT allow takeover when WorkOS email changed
            live.app.store.upsert_user("user_01STALE", "oldcorp@example.com", "Old Corp")
            stale_room = live.app.store.create_room("user_01STALE", "Private Corp Room")["id"]
            workos_users["user_01STALE"] = {
                "id": "user_01STALE",
                "email": "newpersonal@example.com",
                "email_verified": True,
                "first_name": "Old",
                "last_name": "Corp",
            }
            attacker_tok = pb_token(
                "pokebots:acct_attacker",
                email="oldcorp@example.com",
                email_verified=True,
                name="Attacker",
            )
            me_att = await rest.get("/me", headers={"Authorization": f"Bearer {attacker_tok}"})
            assert me_att.status_code == 200
            assert me_att.json()["user"]["id"] == "pokebots:acct_attacker"
            assert (
                await rest.get(
                    f"/rooms/{stale_room}",
                    headers={"Authorization": f"Bearer {attacker_tok}"},
                )
            ).status_code == 404

            # 16. Deleted/unverified WorkOS user cannot be linked, and existing link is revoked
            workos_users["user_01EXISTING"] = {
                "email": "existing@example.com",
                "email_verified": False,
                "first_name": "Elena",
                "last_name": "Vega",
            }
            live.app.user_verifier.legacy._cache.clear()  # simulate cache expiry after WorkOS revocation
            assert (
                await rest.get("/me", headers={"Authorization": f"Bearer {elena_pb}"})
            ).status_code == 401


def test_parse_cors_origins_rejects_userinfo_and_normalizes():
    import pytest
    from rooms.config import parse_cors_origins

    assert parse_cors_origins("HTTPS://App.Pokebots.XYZ/", pokebots_enabled=False) == (
        "https://app.pokebots.xyz",
    )
    with pytest.raises(SystemExit):
        parse_cors_origins("https://user:pass@app.pokebots.xyz", pokebots_enabled=False)


