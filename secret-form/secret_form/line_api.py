"""貼られたアクセストークンで LINE に接続できるかを確かめる。"""

from __future__ import annotations

import json
import urllib.error
import urllib.request

BOT_INFO_URL = "https://api.line.me/v2/bot/info"
TIMEOUT_SECONDS = 10


class CheckError(Exception):
    """画面にそのまま出す文を持つ。値は入れない。"""


def check_access_token(token: str) -> str:
    """つながった公式アカウントの名前を返す。"""
    req = urllib.request.Request(BOT_INFO_URL, headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_SECONDS) as res:  # nosec B310  URL は固定
            name = json.load(res).get("displayName", "")
    except urllib.error.HTTPError as e:
        if e.code == 401:
            raise CheckError("LINE に断られました。トークンを最後まで貼れているか確かめてください") from None
        raise CheckError(f"LINE の確認でエラーになりました (HTTP {e.code})。もう一度保存してください") from None
    except (OSError, ValueError, AttributeError):
        raise CheckError("LINE に接続できませんでした。もう一度保存してください") from None
    return f"LINE に接続できました (アカウント名: {name})"
