"""LINE から受け取った写真を、残す形 (小さい白黒の WebP) に整える。元の写真は残さない。"""

from __future__ import annotations

import io

from PIL import Image, ImageOps, UnidentifiedImageError

MAX_BYTES = 20 * 1024 * 1024
# JPEG は縮めながら展開できるが、ほかの形式は全体を展開するのでメモリを使う (5,000 万画素で約 470MB)
MAX_PIXELS = {"JPEG": 50_000_000, "PNG": 20_000_000, "WEBP": 20_000_000}
# Claude は長い辺 1568px を超える画像を縮めて読む
MAX_EDGE = 1568
WEBP_QUALITY = 60
MEDIA_TYPE = "image/webp"


class ImageError(ValueError):
    """写真として読めない・大きすぎる。"""


def shrink(data: bytes) -> bytes:
    """読み取りにも保管にも、この画像だけを使う。EXIF (位置情報など) は渡さないので残らない。"""
    if len(data) > MAX_BYTES:
        raise ImageError("too large")
    try:
        with Image.open(io.BytesIO(data), formats=tuple(MAX_PIXELS)) as img:
            if img.width * img.height > MAX_PIXELS[img.format]:
                raise ImageError("too many pixels")
            img.thumbnail((MAX_EDGE, MAX_EDGE))
            gray = ImageOps.exif_transpose(img).convert("L")
    except (UnidentifiedImageError, OSError, SyntaxError, Image.DecompressionBombError) as e:
        raise ImageError("not an image") from e
    out = io.BytesIO()
    gray.save(out, format="WEBP", quality=WEBP_QUALITY, method=6)
    return out.getvalue()
