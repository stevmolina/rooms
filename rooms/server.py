"""Rooms server: MCP at /mcp plus the web page, in one process.

    python -m rooms.server
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import httpx
from fastmcp import FastMCP
from fastmcp.server.auth import TokenVerifier
from starlette.middleware import Middleware

from . import tasks
from .auth import build_auth, user_verifier
from .config import Settings
from .db import Database
from .memory import RoomMemory
from .notify import Notifier
from .store import Store
from .tools import INSTRUCTIONS, Listening, register_tools
from .web import register_web

log = logging.getLogger("rooms")
access_log = logging.getLogger("rooms.access")

DEV_HOSTS = {"localhost", "127.0.0.1", "::1"}
_SECRET_PATHS = re.compile(r"^/join/[^/]+")

PURGE_EVERY = 3600
TASK_SWEEP_EVERY = 30


@dataclass
class App:
    settings: Settings
    store: Store
    notifier: Notifier = field(default_factory=Notifier)
    listening: Listening = field(default_factory=Listening)
    user_verifier: TokenVerifier | None = None
    workos_transport: httpx.AsyncBaseTransport | None = None
    memory: RoomMemory = field(init=False)

    @asynccontextmanager
    async def person_waiting(self, user_id: str, room_id: str) -> AsyncIterator[None]:
        """A person holds a wait in this room: they show as online while it lasts."""

        async def beat() -> None:
            while True:
                await asyncio.sleep(self.listening.heartbeat_seconds)
                self.store.touch_person(user_id, room_id)

        self.store.touch_person(user_id, room_id)
        task = asyncio.create_task(beat())
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
            self.store.touch_person(user_id, room_id)

    def __post_init__(self) -> None:
        self.memory = RoomMemory(self.store)
        self.store.on_join = self.notifier.bump
        self.listening.on_listen = self.store.touch_listen
        self.listening.on_stop = self.store.forget_listen


async def _purge_loop(store: Store) -> None:
    while True:
        try:
            removed = store.purge_expired()
            if removed:
                log.info("retention purge removed %s messages", removed)
        except Exception:  # keep the loop alive; log and retry next hour
            log.exception("retention purge failed")
        await asyncio.sleep(PURGE_EVERY)


async def _task_sweep_loop(app: App) -> None:
    while True:
        try:
            for room_id in tasks.expire_due(app.store):
                app.notifier.bump(room_id)
        except Exception:
            log.exception("task claim sweep failed")
        await asyncio.sleep(TASK_SWEEP_EVERY)


def redact_path(path: str) -> str:
    """For logs: no query string (OAuth code/state), no invite tokens."""
    path = path.split("?", 1)[0]
    return _SECRET_PATHS.sub("/join/…", path)


class AccessLog:
    """One line per HTTP request, with secrets redacted. Replaces uvicorn's
    access log, which prints full paths and query strings."""

    def __init__(self, app: Any):
        self.app = app

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        start = time.monotonic()
        status = {"code": 0}

        async def send_wrapper(message: dict) -> None:
            if message["type"] == "http.response.start":
                status["code"] = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            method = scope.get("method", "?")
            path = redact_path(scope.get("path", ""))
            client = ""
            if method == "POST" and path == "/mcp" and status["code"] == 401:
                headers = dict(scope.get("headers", []))
                if headers.get(b"authorization", b"").lower().startswith(b"bearer "):
                    user_agent = headers.get(b"user-agent", b"")
                    client = f" client={hashlib.sha256(user_agent).hexdigest()[:12]}"
            access_log.info(
                "%s %s %s %dms%s",
                method,
                path,
                status["code"] or "-",
                (time.monotonic() - start) * 1000,
                client,
            )


def check_dev_host(settings: Settings) -> None:
    if settings.dev and (urlsplit(settings.base_url).hostname or "") not in DEV_HOSTS:
        raise SystemExit("AUTH_MODE=dev only runs with MCP_BASE_URL on localhost or 127.0.0.1")


def build_server(settings: Settings | None = None) -> FastMCP:
    settings = settings or Settings.from_env()
    check_dev_host(settings)
    store = Store(Database(settings.db_path), files_dir=settings.files_path or None)
    app = App(settings=settings, store=store)

    @asynccontextmanager
    async def lifespan(_: FastMCP) -> AsyncIterator[dict]:
        purge_task = asyncio.create_task(_purge_loop(app.store))
        sweep_task = asyncio.create_task(_task_sweep_loop(app))
        try:
            yield {}
        finally:
            for bg in (purge_task, sweep_task):
                bg.cancel()
                try:
                    await bg
                except asyncio.CancelledError:
                    pass

    verifier = user_verifier(settings, link_store=app.store)
    mcp = FastMCP(
        name="Rooms",
        instructions=INSTRUCTIONS,
        auth=build_auth(settings, verifier),
        lifespan=lifespan,
        mask_error_details=True,
    )
    app.user_verifier = verifier
    register_tools(mcp, app)
    register_web(mcp, app)
    mcp.rooms_app = app  # type: ignore[attr-defined]  # tests reach the store through this
    return mcp


def main() -> None:
    settings = Settings.from_env()
    logging.basicConfig(
        level=settings.log_level,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    build_server(settings).run(
        transport="http",
        host=settings.host,
        port=settings.port,
        path="/mcp",
        middleware=[Middleware(AccessLog)],
        uvicorn_config={"access_log": False},
    )


if __name__ == "__main__":
    main()
