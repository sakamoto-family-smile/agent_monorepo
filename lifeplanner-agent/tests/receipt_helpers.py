"""レシートのテストで使う、架空の写真と読み取り結果。"""

from __future__ import annotations

import io
from typing import Any

from PIL import Image


def photo(size: tuple[int, int] = (60, 80), shade: int = 200, exif: Image.Exif | None = None) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", size, (shade, shade, shade)).save(out, format="JPEG", exif=exif or Image.Exif())
    return out.getvalue()


def output(**change: Any) -> dict[str, Any]:
    """Claude が返す JSON。合計 400 円。"""
    common = {"quantity": 1, "tax_rate": 8, "category": "食費", "subcategory": "食料品", "detail": ""}
    return {
        "is_receipt": True,
        "is_cut_off": False,
        "store": "みどりスーパー",
        "date": "2026-12-20",
        "time": "9:05",
        "items": [
            {"name": "牛乳", "amount": 250, "discount": 0, **common},
            {"name": "パン", "amount": 180, "discount": 30, **common},
        ],
        "discount": 0,
        "tax_added": 0,
        "tax_printed": 0,
        "total": 400,
        "payments": [{"method": "クレジットカード", "amount": 400}],
        **change,
    }
