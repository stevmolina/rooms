"""MCP sign-in: WorkOS AuthKit tokens (or static dev tokens), then a verified email.

The WorkOS access token carries no trustworthy email, so the user is looked up
through the WorkOS API. Only `email_verified is True` counts. Good lookups are
cached for 10 minutes. A definite "no" (email not verified, user not found) is
cached for 60 seconds. Network errors and 5xx answers are never cached, so a
WorkOS hiccup does not lock anyone out.
"""

from __future__ import annotations

import logging
import re
import time
from typing import Any, Protocol

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey
from cryptography.hazmat.primitives.serialization import load_pem_public_key
from fastmcp.server.auth import AuthProvider, TokenVerifier
from fastmcp.server.auth.auth import AccessToken
from fastmcp.server.auth.providers.jwt import JWTVerifier, StaticTokenVerifier
from fastmcp.server.auth.providers.workos import AuthKitProvider

from .config import Settings

log = logging.getLogger("rooms.auth")

USER_CACHE_TTL = 600
DENY_CACHE_TTL = 60
WORKOS_API = "https://api.workos.com"
POKEBOTS_ISSUER = "urn:pokebots:integrations"
POKEBOTS_SUBJECT = re.compile(r"pokebots:[A-Za-z0-9_-]{1,128}")
WORKOS_SUBJECT = re.compile(r"user_[a-zA-Z0-9]+")
CLOCK_SKEW_SECONDS = 5


def display_name(user: dict[str, Any]) -> str:
    first = (user.get("first_name") or "").strip()
    last = (user.get("last_name") or "").strip()
    name = " ".join(p for p in (first, last) if p)
    return name or (user.get("email") or "").split("@", 1)[0] or "someone"


class WorkOSUserVerifier(TokenVerifier):
    """Verify the AuthKit JWT, then require a verified WorkOS user."""

    def __init__(
        self,
        inner: TokenVerifier,
        api_key: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        super().__init__()
        self.inner = inner
        self.api_key = api_key
        self.transport = transport
        self._cache: dict[str, tuple[float, dict[str, str] | None]] = {}

    async def lookup(self, sub: str, *, fresh: bool = False) -> dict[str, str] | None:
        """Return {sub, email, name} for a verified user, or None."""
        if not sub:
            return None
        hit = self._cache.get(sub)
        if not fresh and hit and hit[0] > time.time():
            return hit[1]
        try:
            async with httpx.AsyncClient(timeout=10, transport=self.transport) as client:
                r = await client.get(
                    f"{WORKOS_API}/user_management/users/{sub}",
                    headers={"Authorization": f"Bearer {self.api_key}"},
                )
        except httpx.HTTPError as exc:
            log.warning("workos user lookup error %s", type(exc).__name__)
            return None
        if r.status_code == 404:
            log.info("workos user not found")
            self._cache[sub] = (time.time() + DENY_CACHE_TTL, None)
            return None
        if r.status_code != 200:
            log.warning("workos user lookup failed status=%s", r.status_code)
            return None  # not cached
        try:
            user = r.json()
        except ValueError:
            return None
        if not isinstance(user, dict) or (fresh and user.get("id") != sub):
            return None
        email = (user.get("email") or "").strip().lower()
        if user.get("email_verified") is not True or not email:
            log.info("denied unverified user")
            self._cache[sub] = (time.time() + DENY_CACHE_TTL, None)
            return None
        identity = {"sub": sub, "email": email, "name": display_name(user)}
        self._cache[sub] = (time.time() + USER_CACHE_TTL, identity)
        return identity

    async def verify_token(self, token: str) -> AccessToken | None:
        verified = await self.inner.verify_token(token)
        if verified is None:
            return None
        claims = dict(verified.claims or {})
        identity = await self.lookup(str(claims.get("sub") or ""))
        if identity is None:
            return None
        # Never trust email or name claims from the token itself.
        claims.update(identity)
        return verified.model_copy(update={"claims": claims})


def dev_verifier(settings: Settings) -> TokenVerifier:
    return StaticTokenVerifier(
        tokens={
            token: {
                "client_id": "dev-client",
                "scopes": [],
                "sub": u.sub,
                "email": u.email,
                "name": u.name,
            }
            for token, u in settings.dev_tokens.items()
        }
    )


def legacy_user_verifier(settings: Settings) -> TokenVerifier:
    if settings.dev:
        return dev_verifier(settings)
    inner = JWTVerifier(
        jwks_uri=f"{settings.authkit_domain}/oauth2/jwks",
        issuer=settings.authkit_domain,
        algorithm="RS256",
        audience=settings.mcp_url,
    )
    return WorkOSUserVerifier(inner, settings.workos_api_key)


def claims_pokebots_issuer(token: str) -> bool:
    try:
        claims = jwt.decode(token, options={"verify_signature": False})
    except (jwt.PyJWTError, ValueError):
        return False
    return claims.get("iss") == POKEBOTS_ISSUER


_VERIFIED_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class PokebotsLinkStore(Protocol):
    def get_pokebots_link(self, pokebots_sub: str) -> dict[str, str] | None: ...

    def find_pokebots_email_candidate(
        self, pokebots_sub: str, verified_email: str
    ) -> dict[str, str] | None: ...

    def resolve_pokebots_user(
        self,
        pokebots_sub: str,
        verified_email: str,
        name: str,
        allow_email_link: bool = True,
        expected_target_id: str | None = None,
    ) -> dict[str, str]: ...


def _verified_email_claim(claims: dict[str, Any]) -> tuple[bool, str]:
    """Extract a verified email from a signed Pokebots token.

    Returns `(valid, normalized_email)`. Only `email_verified is True` (exact
    boolean, never truthy strings/ints) counts. Unverified emails are ignored
    (`(True, "")`); malformed email combined with `email_verified is True` is
    rejected (`(False, "")`).
    """
    verified = claims.get("email_verified")
    if verified is not True:
        return True, ""
    raw = claims.get("email")
    if not isinstance(raw, str):
        return False, ""
    email = raw.strip().lower()
    if (
        not email
        or len(email) > 254
        or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in email)
        or not _VERIFIED_EMAIL_RE.fullmatch(email)
    ):
        return False, ""
    return True, email


class IntegrationVerifier(TokenVerifier):
    """Accept short-lived Pokebots RS256 integration tokens alongside WorkOS/dev tokens."""

    def __init__(
        self,
        legacy: TokenVerifier,
        public_pem: str,
        workos_issuer: str,
        link_store: PokebotsLinkStore | None = None,
    ):
        super().__init__()
        self.legacy = legacy
        self.workos_issuer = workos_issuer
        self.link_store = link_store
        self.key: RSAPublicKey | None = None
        if public_pem.strip():
            try:
                key = load_pem_public_key(public_pem.replace("\\n", "\n").strip().encode())
            except ValueError:
                raise SystemExit("Invalid POKEBOTS_INTEGRATION_PUBLIC_KEY") from None
            if not isinstance(key, RSAPublicKey):
                raise SystemExit("POKEBOTS_INTEGRATION_PUBLIC_KEY must be an RSA public key")
            self.key = key

    async def verify_token(self, token: str) -> AccessToken | None:
        if not claims_pokebots_issuer(token):
            return await self.legacy.verify_token(token)
        if self.key is None:
            return None
        try:
            claims = jwt.decode(
                token,
                self.key,
                algorithms=["RS256"],
                issuer=POKEBOTS_ISSUER,
                audience="rooms",
                options={
                    "require": ["iss", "aud", "sub", "iat", "exp", "scope"],
                    "strict_aud": True,
                    "verify_iat": False,
                    "verify_exp": False,
                },
            )
        except (jwt.PyJWTError, ValueError, TypeError, OverflowError):
            return None

        sub, iat, exp = claims["sub"], claims["iat"], claims["exp"]
        now = time.time()
        if (
            not isinstance(sub, str)
            or not POKEBOTS_SUBJECT.fullmatch(sub)
            or claims["scope"] != "integration:use"
            or type(iat) is not int
            or type(exp) is not int
            or not 0 <= iat <= now + CLOCK_SKEW_SECONDS
            or not now < exp <= (1 << 53) - 1
            or not 0 < exp - iat <= 300
        ):
            return None

        profile = claims.get("profile")
        if "profile" in claims and profile != "native":
            return None

        email_ok, verified_email = _verified_email_claim(claims)
        if not email_ok:
            return None
        raw_name = claims.get("name")
        if "name" in claims and raw_name is not None and not isinstance(raw_name, str):
            return None
        token_name = (raw_name or "").strip()[:80]

        linked = claims.get("linked_workos_sub")
        linked_issuer = claims.get("linked_workos_iss")
        if "linked_workos_sub" in claims:
            if (
                profile == "native"
                or not isinstance(linked, str)
                or not WORKOS_SUBJECT.fullmatch(linked)
                or linked_issuer != self.workos_issuer
                or not isinstance(self.legacy, WorkOSUserVerifier)
            ):
                return None
            if self.link_store is not None:
                existing = self.link_store.get_pokebots_link(sub)
                if existing is not None and existing["sub"] != linked:
                    return None
            identity = await self.legacy.lookup(linked, fresh=True)
            if identity is None:
                return None
        else:
            if "linked_workos_iss" in claims:
                return None
            allow_email_link = profile != "native"
            if self.link_store is not None:
                identity = await self._resolve_via_store(
                    sub, verified_email, token_name, allow_email_link=allow_email_link
                )
                if identity is None:
                    return None
            else:
                fallback_name = token_name or (
                    verified_email.split("@", 1)[0] if verified_email else "Pokebots user"
                )
                identity = {"sub": sub, "email": verified_email, "name": fallback_name}

        return AccessToken(
            token=token,
            client_id="pokebots",
            scopes=["integration:use"],
            expires_at=exp,
            claims=identity,
        )

    async def _resolve_via_store(
        self,
        pokebots_sub: str,
        verified_email: str,
        token_name: str,
        *,
        allow_email_link: bool,
    ) -> dict[str, str] | None:
        assert self.link_store is not None
        if not allow_email_link:
            return self.link_store.resolve_pokebots_user(
                pokebots_sub, verified_email, token_name, allow_email_link=False
            )

        existing = self.link_store.get_pokebots_link(pokebots_sub)
        if existing is not None:
            if isinstance(self.legacy, WorkOSUserVerifier) and WORKOS_SUBJECT.fullmatch(
                existing["sub"]
            ):
                live = await self.legacy.lookup(existing["sub"])
                if live is None:
                    return None
                return live
            return {
                "sub": existing["sub"],
                "email": existing["email"],
                "name": existing["name"],
            }

        if verified_email:
            candidate = self.link_store.find_pokebots_email_candidate(
                pokebots_sub, verified_email
            )
            if candidate is not None:
                fresh_workos: dict[str, str] | None = None
                if isinstance(self.legacy, WorkOSUserVerifier) and WORKOS_SUBJECT.fullmatch(
                    candidate["sub"]
                ):
                    fresh_workos = await self.legacy.lookup(candidate["sub"], fresh=True)
                    if (
                        fresh_workos is None
                        or fresh_workos["email"].strip().lower() != verified_email
                    ):
                        return self.link_store.resolve_pokebots_user(
                            pokebots_sub, verified_email, token_name, allow_email_link=False
                        )
                resolved = self.link_store.resolve_pokebots_user(
                    pokebots_sub,
                    verified_email,
                    token_name,
                    allow_email_link=True,
                    expected_target_id=candidate["sub"],
                )
                if fresh_workos is not None and resolved["sub"] == candidate["sub"]:
                    return fresh_workos
                return resolved

        return self.link_store.resolve_pokebots_user(
            pokebots_sub, verified_email, token_name, allow_email_link=False
        )


class DomainGuardVerifier(TokenVerifier):
    """Reject any identity whose email is outside ALLOWED_EMAIL_DOMAINS (a plain 401)."""

    def __init__(self, inner: TokenVerifier, settings: Settings):
        super().__init__()
        self.inner = inner
        self.settings = settings

    async def verify_token(self, token: str) -> AccessToken | None:
        verified = await self.inner.verify_token(token)
        if verified is None:
            return None
        email = (verified.claims or {}).get("email")
        if not self.settings.email_allowed(email if isinstance(email, str) else ""):
            log.info("denied email domain")
            return None
        return verified


def user_verifier(
    settings: Settings,
    link_store: PokebotsLinkStore | None = None,
) -> TokenVerifier:
    verifier: TokenVerifier = IntegrationVerifier(
        legacy_user_verifier(settings),
        settings.pokebots_integration_public_key,
        settings.authkit_domain,
        link_store=link_store,
    )
    if settings.allowed_email_domains:
        verifier = DomainGuardVerifier(verifier, settings)
    return verifier


def build_auth(
    settings: Settings, verifier: TokenVerifier | None = None
) -> AuthProvider:
    verifier = verifier or user_verifier(settings)
    if settings.dev:
        return verifier
    return AuthKitProvider(
        authkit_domain=settings.authkit_domain,
        base_url=settings.base_url,
        client_id=settings.workos_client_id or None,
        token_verifier=verifier,
        resource_name="Rooms",
    )
