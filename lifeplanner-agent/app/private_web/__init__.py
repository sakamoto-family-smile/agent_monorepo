"""Tailscale につないだ人だけに見せる Web ページの土台。

家計には依存しない。ほかのエージェントで使うときは、このディレクトリを共通パッケージに移す。
"""

from private_web.server import serve
from private_web.site import Page, create_private_app

__all__ = ["Page", "create_private_app", "serve"]
