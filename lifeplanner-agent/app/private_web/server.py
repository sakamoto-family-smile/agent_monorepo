"""いま動いているプロセスの中で、もう 1 つのポートを受ける。"""

from __future__ import annotations

import asyncio
import contextlib
import socket
from collections.abc import AsyncIterator, Iterator

import uvicorn
from starlette.types import ASGIApp

_STOP_TIMEOUT_SEC = 5


class _Server(uvicorn.Server):
    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        """終了の合図は、もとのサーバーが受ける。"""
        yield


@contextlib.asynccontextmanager
async def serve(app: ASGIApp, *, port: int) -> AsyncIterator[int]:
    """app を port で受ける。ポートが使えなければ OSError。"""
    # 隣の Tailscale のコンテナから届くように開く。ホストには出さない (compose の ports に書かない)
    listener = socket.create_server(("0.0.0.0", port))  # noqa: S104  # nosec B104
    server = _Server(
        uvicorn.Config(
            app,
            lifespan="off",
            log_config=None,
            access_log=False,
            proxy_headers=False,
            server_header=False,
            timeout_graceful_shutdown=_STOP_TIMEOUT_SEC,
        )
    )
    task = asyncio.create_task(server.serve(sockets=[listener]))
    try:
        yield listener.getsockname()[1]
    finally:
        server.should_exit = True
        await task
