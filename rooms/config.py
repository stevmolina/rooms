"""Settings from the environment. Read once, when the server is built."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from urllib.parse import urlsplit


def _bool(value: str | None, default: bool) -> bool:
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class DevUser:
    sub: str
    email: str
    name: str


DEFAULT_POKEBOTS_CORS_ORIGINS = ("https://app.pokebots.xyz", "https://openbot.run")


def parse_cors_origins(raw: str | None, *, pokebots_enabled: bool) -> tuple[str, ...]:
    """Parse comma-separated CORS origins for /api/v1 (Bearer-only, never wildcard)."""
    if raw is None or not raw.strip():
        return DEFAULT_POKEBOTS_CORS_ORIGINS if pokebots_enabled else ()
    cleaned = raw.strip()
    if cleaned.lower() == "none":
        return ()
    out: list[str] = []
    for item in cleaned.split(","):
        origin = item.strip().rstrip("/")
        if not origin:
            continue
        parts = urlsplit(origin)
        if (
            parts.scheme not in {"http", "https"}
            or not parts.netloc
            or parts.username is not None
            or parts.password is not None
            or parts.path
            or parts.query
            or parts.fragment
        ):
            raise SystemExit(f"bad ROOMS_CORS_ORIGINS entry {origin!r}: want scheme://host[:port]")
        norm = f"{parts.scheme.lower()}://{parts.netloc.lower()}"
        if norm not in out:
            out.append(norm)
    return tuple(out)


def parse_allowed_domains(raw: str | None) -> tuple[str, ...]:
    """Parse ALLOWED_EMAIL_DOMAINS: comma-separated, case-insensitive, optional leading "@"."""
    out: list[str] = []
    for item in (raw or "").split(","):
        domain = item.strip().lower()
        if domain.startswith("@"):
            domain = domain[1:]
        if not domain:
            continue
        if "." not in domain or any(ch.isspace() or ch == "@" for ch in domain) or domain.startswith(".") or domain.endswith("."):
            raise SystemExit(f"bad ALLOWED_EMAIL_DOMAINS entry {item.strip()!r}: want a domain like example.com")
        if domain not in out:
            out.append(domain)
    return tuple(out)


@dataclass(frozen=True)
class Settings:
    auth_mode: str = "workos"
    base_url: str = "http://localhost:8080"
    authkit_domain: str = ""
    workos_api_key: str = ""
    workos_client_id: str = ""
    db_path: str = "./data/rooms.db"
    dev_tokens: dict[str, DevUser] = field(default_factory=dict)
    cookie_secure: bool = True
    host: str = "0.0.0.0"
    port: int = 8080
    log_level: str = "INFO"
    pokebots_integration_public_key: str = ""
    cors_origins: tuple[str, ...] = ()
    allowed_email_domains: tuple[str, ...] = ()

    def email_allowed(self, email: str | None) -> bool:
        """True when no domain limit is set, or the email's domain is exactly one of them."""
        if not self.allowed_email_domains:
            return True
        _, at, domain = (email or "").strip().lower().rpartition("@")
        return bool(at) and domain in self.allowed_email_domains

    @property
    def mcp_url(self) -> str:
        return self.base_url + "/mcp"

    @property
    def origin(self) -> str:
        parts = urlsplit(self.base_url)
        return f"{parts.scheme}://{parts.netloc}"

    @property
    def dev(self) -> bool:
        return self.auth_mode == "dev"

    @classmethod
    def from_env(cls) -> Settings:
        mode = os.getenv("AUTH_MODE", "workos").strip() or "workos"
        if mode not in {"workos", "dev"}:
            raise SystemExit(f"unknown AUTH_MODE {mode!r}; use 'workos' or 'dev'")
        pokebots_key = os.getenv("POKEBOTS_INTEGRATION_PUBLIC_KEY", "")
        s = cls(
            auth_mode=mode,
            pokebots_integration_public_key=pokebots_key,
            cors_origins=parse_cors_origins(
                os.getenv("ROOMS_CORS_ORIGINS"),
                pokebots_enabled=bool(pokebots_key.strip()),
            ),
            base_url=os.getenv("MCP_BASE_URL", "http://localhost:8080").strip().rstrip("/"),
            authkit_domain=os.getenv("AUTHKIT_DOMAIN", "").strip().rstrip("/"),
            workos_api_key=os.getenv("WORKOS_API_KEY", "").strip(),
            workos_client_id=os.getenv("WORKOS_CLIENT_ID", "").strip(),
            db_path=os.getenv("ROOMS_DB", "./data/rooms.db").strip() or "./data/rooms.db",
            dev_tokens=parse_dev_tokens(os.getenv("DEV_TOKENS", "")) if mode == "dev" else {},
            cookie_secure=_bool(os.getenv("COOKIE_SECURE"), True),
            allowed_email_domains=parse_allowed_domains(os.getenv("ALLOWED_EMAIL_DOMAINS")),
            host=os.getenv("HOST", "0.0.0.0").strip() or "0.0.0.0",
            port=int(os.getenv("PORT", "8080")),
            log_level=os.getenv("LOG_LEVEL", "INFO").strip().upper() or "INFO",
        )
        s.validate()
        return s

    def validate(self) -> None:
        if self.auth_mode == "workos":
            missing = [
                name
                for name, value in (
                    ("MCP_BASE_URL", os.getenv("MCP_BASE_URL", "").strip()),
                    ("AUTHKIT_DOMAIN", self.authkit_domain),
                    ("WORKOS_API_KEY", self.workos_api_key),
                    ("WORKOS_CLIENT_ID", self.workos_client_id),
                )
                if not value
            ]
            if missing:
                raise SystemExit("missing required env vars: " + ", ".join(missing))
        elif not self.dev_tokens:
            raise SystemExit("AUTH_MODE=dev needs DEV_TOKENS=token:sub:email:Name,...")


def parse_dev_tokens(raw: str) -> dict[str, DevUser]:
    """Parse "token:sub:email:Name,token2:sub2:email2:Name 2"."""
    out: dict[str, DevUser] = {}
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        parts = item.split(":", 3)
        if len(parts) != 4 or not all(p.strip() for p in parts):
            raise SystemExit(f"bad DEV_TOKENS entry {item.split(':', 1)[0]!r}: want token:sub:email:Name")
        token, sub, email, name = (p.strip() for p in parts)
        out[token] = DevUser(sub=sub, email=email.lower(), name=name)
    return out
