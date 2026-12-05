"""couple-roster-bot の backend (PROPOSAL-0021)。

    uvicorn app.main:create_app --factory --host 0.0.0.0 --port 8080

起動時に DB を最新のスキーマにする。DATABASE_URL が sqlite なら Mac mini、postgresql なら Cloud Run を想定。
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import sqlalchemy as sa
from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool

from app import webhook
from app.config import Settings
from app.db import engine as db
from app.deps import Clock, Deps, utcnow
from app.liff import routes as liff_routes
from app.liff.auth import IdTokenVerifier, LineIdTokenVerifier
from app.line.api import HttpLineApi, LineApi

logger = logging.getLogger(__name__)


async def open_deps(
    settings: Settings,
    line: LineApi | None = None,
    clock: Clock = utcnow,
    verifier: IdTokenVerifier | None = None,
) -> Deps:
    await asyncio.to_thread(db.upgrade, settings.database_url)
    if not settings.allowed_users:
        logger.warning("ALLOWED_LINE_USER_IDS が空なので、誰の操作も受け付けません")
    if not settings.line_configured:
        logger.warning("LINE_CHANNEL_SECRET / LINE_CHANNEL_ACCESS_TOKEN が未設定なので、webhook は 503 を返します")
    if not settings.liff_configured:
        logger.warning("LIFF_ID / LINE_LOGIN_CHANNEL_ID が未設定なので、登録・編集のフォームは 503 を返します")
    engine = db.make_engine(settings.database_url)
    api = line or HttpLineApi(settings.line_channel_access_token)
    return Deps(settings=settings, engine=engine, line=api, verifier=verifier or LineIdTokenVerifier(), clock=clock)


async def close_deps(deps: Deps) -> None:
    if isinstance(deps.line, HttpLineApi):
        await deps.line.close()
    if isinstance(deps.verifier, LineIdTokenVerifier):
        await deps.verifier.close()
    deps.engine.dispose()


def _ping(deps: Deps) -> None:
    with deps.engine.connect() as conn:
        conn.execute(sa.text("SELECT 1"))


def create_app(
    settings: Settings | None = None,
    line: LineApi | None = None,
    clock: Clock = utcnow,
    verifier: IdTokenVerifier | None = None,
) -> FastAPI:
    settings = settings or Settings.from_env()
    if not logging.getLogger().handlers:
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        deps = await open_deps(settings, line, clock, verifier)
        app.state.deps = deps
        try:
            yield
        finally:
            await close_deps(deps)

    # 本番では docs・OpenAPI を出さない (Funnel で公開するのは決めたパスだけだが念のため)
    app = FastAPI(
        title="couple-roster-bot",
        lifespan=lifespan,
        docs_url=None if settings.is_prod else "/docs",
        redoc_url=None,
        openapi_url=None if settings.is_prod else "/openapi.json",
    )
    app.include_router(webhook.router)
    app.include_router(liff_routes.page_router)
    app.include_router(liff_routes.api_router)

    @app.get("/health")
    async def health(request: Request) -> dict[str, bool]:
        await run_in_threadpool(_ping, request.app.state.deps)
        return {"ok": True}

    return app
