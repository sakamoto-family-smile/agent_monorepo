"""ページの登録。1 ページは、静的ファイルのディレクトリと、JSON を作る関数 1 つ。

    /                  最初のページへ移す
    /<name>/           <directory>/index.html
    /<name>/data       load() の結果 (JSON)
    /<name>/*          <directory> のほかのファイル
    /static/*          どのページでも使う見た目とグラフの部品 (private_web/static)
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from private_web.gate import TailscaleGate
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse
from starlette.routing import BaseRoute, Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp

_STATIC = Path(__file__).parent / "static"


@dataclass(frozen=True)
class Page:
    name: str  # URL の最初の部分
    directory: Path
    load: Callable[[], Awaitable[dict[str, Any]]]


def _redirect(path: str, to: str) -> Route:
    # 絶対 URL を作らせない (Tailscale の内側は http なので、http:// へ移ってしまう)
    return Route(path, lambda _: RedirectResponse(to), methods=["GET"])


def _page_routes(page: Page) -> list[BaseRoute]:
    async def data(_: Request) -> JSONResponse:
        return JSONResponse(await page.load())

    return [
        _redirect(f"/{page.name}", f"/{page.name}/"),
        Route(f"/{page.name}/data", data, methods=["GET"]),
        Mount(f"/{page.name}", StaticFiles(directory=page.directory, html=True)),
    ]


def create_private_app(pages: tuple[Page, ...], *, allowed_users: frozenset[str]) -> ASGIApp:
    app = Starlette(
        routes=[
            _redirect("/", f"/{pages[0].name}/"),
            Mount("/static", StaticFiles(directory=_STATIC)),
            *(route for page in pages for route in _page_routes(page)),
        ]
    )
    app.router.redirect_slashes = False
    return TailscaleGate(app, allowed_users=allowed_users)
