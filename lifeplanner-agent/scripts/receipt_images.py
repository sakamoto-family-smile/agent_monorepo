"""評価用の架空のレシートの画像を作る (scripts/eval_receipts.py から使う)。店・品目・番号はすべて作り物。"""

from __future__ import annotations

import io
import random
from dataclasses import dataclass, field

from PIL import Image, ImageDraw, ImageFilter, ImageFont

FONT = "/System/Library/Fonts/ヒラギノ角ゴシック W3.ttc"
_WIDTH, _LINE, _MARGIN = 900, 54, 50


@dataclass(frozen=True)
class Item:
    name: str
    amount: int  # 値引き前の、行に印字される金額
    quantity: int = 1
    discount: int = 0
    reduced: bool = True  # 軽減税率 8%


@dataclass(frozen=True)
class Sample:
    key: str
    store: str
    when: str  # YYYY-MM-DD HH:MM
    items: tuple[Item, ...]
    tax_included: bool = True
    tax_note: bool = False  # 税をカッコ書きで印字する (外税・内税のどちらでも)
    payments: tuple[tuple[str, int], ...] = ()  # 空なら全額クレジット
    extra: tuple[str, ...] = ()  # 末尾に印字する文
    cut: bool = False  # 下を切り、合計を写さない
    tilt: float = 1.0
    tags: tuple[str, ...] = field(default=())

    @property
    def subtotal(self) -> int:
        return sum(i.amount - i.discount for i in self.items)

    @property
    def tax(self) -> int:
        if self.tax_included:
            return 0
        reduced = sum(i.amount - i.discount for i in self.items if i.reduced)
        return reduced * 8 // 100 + (self.subtotal - reduced) * 10 // 100

    @property
    def total(self) -> int:
        return self.subtotal + self.tax

    @property
    def paid(self) -> tuple[tuple[str, int], ...]:
        return self.payments or (("クレジット", self.total),)


def _tax_notes(s: Sample) -> list[tuple[str, str]]:
    """「(税込 8% 対象額 / 8% 消費税等)」だけを印字し、外税かどうかを書かない店の形。"""
    rows = []
    for rate, is_reduced in ((8, True), (10, False)):
        base = sum(i.amount - i.discount for i in s.items if i.reduced == is_reduced)
        if not base:
            continue
        tax = base * rate // (100 + rate) if s.tax_included else base * rate // 100
        rows += [
            (f"( 税込 {rate}.0% 対象額", f"¥{base if s.tax_included else base + tax:,})"),
            (f"(      {rate}.0% 消費税等", f"¥{tax:,})"),
        ]
    return rows


def _rows(s: Sample) -> list[tuple[str, str]]:
    day, clock = s.when.split()
    rows = [(s.store, ""), (f"{day.replace('-', '/')} {clock}", "レジ 003"), ("領 収 書", ""), ("", "")]
    for i in s.items:
        rows.append((f"{i.name}{' ※' if i.reduced else ''}", f"¥{i.amount:,}"))
        if i.quantity > 1:
            rows.append((f"   {i.quantity}コ × 単{i.amount // i.quantity}", ""))
        if i.discount:
            rows.append(("   割引", f"-{i.discount:,}"))
    rows += [("", ""), ("小計", f"¥{s.subtotal:,}")]
    if s.tax_note:
        rows += _tax_notes(s)
    elif s.tax:
        rows.append(("外税", f"¥{s.tax:,}"))
    rows.append(("合計", f"¥{s.total:,}"))
    rows += [(name, f"¥{amount:,}") for name, amount in s.paid]
    rows += [("会員番号", "2900000012345678"), ("※は軽減税率(8%)対象", ""), *((line, "") for line in s.extra)]
    return rows


def draw(sample: Sample) -> bytes:
    """紙を斜めから撮ったような 12M 画素の JPEG。"""
    rng = random.Random(sample.key)  # nosec B311  見た目のばらつきだけに使う
    rows = _rows(sample)
    paper = Image.new("RGB", (_WIDTH, _LINE * len(rows) + _MARGIN * 2), (246, 243, 236))
    pen, font = ImageDraw.Draw(paper), ImageFont.truetype(FONT, 34)
    for n, (left, right) in enumerate(rows):
        y = _MARGIN + n * _LINE
        pen.text((_MARGIN, y), left, font=font, fill=(45, 45, 50))
        pen.text((_WIDTH - _MARGIN, y), right, font=font, fill=(45, 45, 50), anchor="ra")
    if sample.cut:
        paper = paper.crop((0, 0, _WIDTH, _MARGIN + _LINE * (4 + len(sample.items) * 2 // 3)))
    photo = Image.new("RGB", (3024, 4032), (118, 88, 62))
    scale = min(2500 / paper.width, 3700 / paper.height)
    paper = paper.resize((int(paper.width * scale), int(paper.height * scale)), Image.Resampling.BICUBIC)
    turned = paper.convert("RGBA").rotate(sample.tilt, expand=True, resample=Image.Resampling.BICUBIC)
    photo.paste(turned, ((3024 - turned.width) // 2, (4032 - turned.height) // 2), turned)
    noise = Image.effect_noise(photo.size, 28).convert("RGB")
    shade = Image.linear_gradient("L").rotate(rng.choice((0, 90, 180))).resize(photo.size).convert("RGB")
    photo = Image.blend(Image.blend(photo, noise, 0.10), shade, 0.10).filter(ImageFilter.GaussianBlur(1.6))
    out = io.BytesIO()
    photo.save(out, "JPEG", quality=90)
    return out.getvalue()
