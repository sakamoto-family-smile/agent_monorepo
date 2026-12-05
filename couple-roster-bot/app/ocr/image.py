"""LINE から受け取った写真を、読み取りに送る形に整える (PROPOSAL-0021 §4.6)。

- 向きを EXIF に合わせて直し、長い辺を MAX_EDGE に縮めて JPEG にし直す
  (Claude の画像入力の上限より小さくし、位置情報などの EXIF を落とす)
- 画像として読めないもの・大きすぎるものは ImageError
"""
from __future__ import annotations

import io

from PIL import Image, ImageOps, UnidentifiedImageError

# LINE の写真は「オリジナル画質」でも 20 MB 程度まで
MAX_BYTES = 20 * 1024 * 1024
# 画素数の上限 (展開すると巨大になる画像を弾く)
MAX_PIXELS = 50_000_000
# Claude は長い辺 1568px を超える画像を縮めて読む。先に縮めて送る量を減らす
MAX_EDGE = 1568
JPEG_QUALITY = 85
MEDIA_TYPE = "image/jpeg"


class ImageError(ValueError):
    """写真として読めない。"""


def prepare_image(data: bytes) -> bytes:
    if not data:
        raise ImageError("empty image")
    if len(data) > MAX_BYTES:
        raise ImageError("image too large")
    try:
        with Image.open(io.BytesIO(data)) as img:
            if img.width * img.height > MAX_PIXELS:
                raise ImageError("too many pixels")
            img.load()
            fixed = ImageOps.exif_transpose(img) or img
            rgb = fixed.convert("RGB")
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as e:
        raise ImageError("not an image") from e
    rgb.thumbnail((MAX_EDGE, MAX_EDGE))
    out = io.BytesIO()
    # exif を渡さないので、位置情報などは残らない
    rgb.save(out, format="JPEG", quality=JPEG_QUALITY, optimize=True)
    return out.getvalue()
