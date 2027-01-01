"""人が「合っています」と答えたレシートを正解にして、読み取りの精度を数える。品名や金額は出さない。

    python -m services.receipts.accuracy              # これまでの読み取り
    python -m services.receipts.accuracy --again 10   # 新しい 10 枚を今の設定で読み直す (定額プランの枠を使う)
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections import Counter
from dataclasses import replace

from repositories.receipt import confirmed_receipts
from services import database
from services.receipts import store
from services.receipts.content import load, renumber, restore
from services.receipts.learned import apply_learned
from services.receipts.parse import WHOLE, ReadReceipt
from services.receipts.reader import ReadError, ReceiptReader, get_receipt_reader
from sqlalchemy.ext.asyncio import AsyncSession


def _squeeze(text: str) -> str:
    return text.replace(" ", "")


def mistakes(read: ReadReceipt, truth: ReadReceipt) -> set[str]:
    """食い違った項目の名前。"""
    got = {i.position: i for i in read.items}
    want = {i.position: i for i in truth.items}
    pairs = [(got[p], want[p]) for p in got.keys() & want.keys()]
    checks = {
        "店名": _squeeze(read.store) != _squeeze(truth.store),
        "日付": read.purchased_on != truth.purchased_on,
        "合計": read.total != truth.total,
        "税・値引き": (read.tax, read.discount) != (truth.tax, truth.discount),
        "支払い": sorted(read.payments) != sorted(truth.payments),
        "品目の数": got.keys() != want.keys(),
        "品名": any(_squeeze(a.name) != _squeeze(b.name) for a, b in pairs),
        "金額": any((a.amount, a.quantity, a.discount) != (b.amount, b.quantity, b.discount) for a, b in pairs),
        # 品目の無いものの分類は、読み取らずに人に聞いている
        "分類": any(
            (a.category, a.subcategory, a.detail) != (b.category, b.subcategory, b.detail)
            for a, b in pairs
            if a.name != WHOLE
        ),
    }
    return {name for name, is_wrong in checks.items() if is_wrong}


def _align(read: ReadReceipt, truth: ReadReceipt) -> ReadReceipt:
    """人が足した品は最後に付くので、順番ではなく品名で正解と組にする。残りは順に組にする。"""
    rest = list(read.items)
    pairs = {}
    for want in truth.items:
        found = next((i for i in rest if _squeeze(i.name) == _squeeze(want.name)), None)
        if found is not None:
            rest.remove(found)
            pairs[want.position] = found
    free = [i.position for i in truth.items if i.position not in pairs]
    extra = range(len(truth.items) + 1, len(truth.items) + len(rest) + 1)
    pairs |= dict(zip([*free, *extra], rest, strict=False))
    return replace(read, items=tuple(replace(item, position=p) for p, item in sorted(pairs.items())))


async def past(session: AsyncSession) -> dict[int, set[str]]:
    """レシートの番号 → 人が直した項目。"""
    return {
        receipt.id: mistakes(restore(receipt.original), await load(session, receipt)) if receipt.original else set()
        for receipt in await confirmed_receipts(session)
    }


async def read_again(session: AsyncSession, reader: ReceiptReader, *, limit: int) -> dict[int, set[str]]:
    """写真が残っているものを新しい順に読み直す。そのレシート自身の直しは使わない。読めなければ飛ばす。"""
    receipts = [r for r in await confirmed_receipts(session) if r.image_name][:limit]
    result = {}
    for receipt in receipts:
        truth = renumber(await load(session, receipt))
        await session.commit()  # LLM を待つ間、DB を掴まない
        try:
            read = await reader.read(await asyncio.to_thread(store.load, receipt.image_name))
        except (ReadError, OSError) as e:
            print(f"{receipt.id}: 読めませんでした ({type(e).__name__})", file=sys.stderr)
            continue
        if read is None:
            result[receipt.id] = {"レシートと判断できず"}
            continue
        learned = await apply_learned(session, receipt.household_id, read, before_id=receipt.id)
        result[receipt.id] = mistakes(_align(learned.read, truth), truth)
    return result


def summarize(result: dict[int, set[str]]) -> str:
    if not result:
        return "「合っています」と答えたレシートがまだありません。"
    right = sum(not wrong for wrong in result.values())
    counts = Counter(name for wrong in result.values() for name in wrong)
    lines = [f"全部正しい {right}/{len(result)} 枚", *(f"  {name}の違い {n} 枚" for name, n in counts.most_common())]
    return "\n".join(lines)


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--again", type=int, default=0, metavar="N", help="新しい N 枚を読み直す")
    args = parser.parse_args()
    async with database.session_scope() as session:
        if not args.again:
            print(summarize(await past(session)))
            return 0
        reader = get_receipt_reader()
        if reader is None:
            print("レシートの読み取りの設定がありません", file=sys.stderr)
            return 2
        print(summarize(await read_again(session, reader, limit=args.again)))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
