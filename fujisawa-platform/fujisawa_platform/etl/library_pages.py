"""weekly_crawl が sitemap.xml とは別に取り込む、藤沢市図書館サイトのページ。

図書館の開館時間や借り方は市の本体サイトに無く、別サイト (www.lib.city.fujisawa.kanagawa.jp) にある。
このサイトには sitemap.xml が無いので、取り込むページをここに並べる。

お知らせ・イベント・蔵書検索は入れない (入れ替わりが早く、古い情報を答えてしまうため)。
URL はリダイレクト後の形 (ディレクトリは末尾 `/`) で書く。
"""

from __future__ import annotations

from typing import Final

_BASE: Final = "https://www.lib.city.fujisawa.kanagawa.jp"

_PATHS: Final[tuple[str, ...]] = (
    # 各館の案内
    "/libguide/general/",
    "/libguide/minami/",
    "/libguide/tsujido/",
    "/libguide/shonanoba/",
    "/braille/",
    "/guide/civic.html",  # 市民図書室 11 か所
    # 利用案内
    "/guide/hour.html",
    "/guide/close.html",
    "/guide/eligible.html",
    "/guide/link.html",
    "/guide/membership.html",
    "/guide/borrow.html",
    "/guide/return.html",
    "/guide/extend.html",
    "/guide/limit.html",
    "/guide/lost.html",
    "/guide/reserve/",
    "/guide/reserve/step.html",
    "/guide/after_reserve.html",
    "/guide/pickup.html",
    "/guide/seat.html",
    "/guide/study_room.html",
    "/guide/hall.html",
    "/guide/copy.html",
    "/guide/parking.html",
    "/guide/handicap.html",
    "/faq/",
)

LIBRARY_PAGE_URLS: Final[tuple[str, ...]] = tuple(_BASE + path for path in _PATHS)

__all__ = ["LIBRARY_PAGE_URLS"]
