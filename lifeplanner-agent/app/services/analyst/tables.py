"""道具の結果をそのまま読める文にする。LLM の文章が使えないときに代わりに送る。"""

from __future__ import annotations

from typing import Any

_MAX_LINES = 15


def _partial_note(data: dict[str, Any]) -> list[str]:
    missing = data.get("coverage", {}).get("not_imported")
    return [f"※未取り込みの期間があります: {'、'.join(missing)}"] if missing else []


def _signed(yen: int) -> str:
    return f"{yen:+,}円" if yen else "±0円"


def not_imported(period: str) -> str:
    return f"{period}\nこの期間のデータはまだ取り込まれていません。"


def aggregate(data: dict[str, Any]) -> str:
    lines = [data["condition"], f"合計 {data['total_yen']:,}円 ({data['transaction_count']}件)"]
    if "monthly_average_yen" in data:
        lines.append(f"月平均 {data['monthly_average_yen']:,}円")
    for row in data.get("groups", [])[:_MAX_LINES]:
        amount = f"{row['amount_yen']:,}円" if "amount_yen" in row else row["status"]
        lines.append(f"・{row['name']} {amount}")
    if "others" in data:
        lines.append(f"・そのほか {data['others']['amount_yen']:,}円")
    return "\n".join(lines + _partial_note(data))


def balance(data: dict[str, Any]) -> str:
    lines = [
        data["condition"],
        f"収入 {data['income_yen']:,}円",
        f"支出 {data['expense_yen']:,}円",
        f"収支 {_signed(data['balance_yen'])}",
    ]
    if len(data["months"]) > 1:
        for row in data["months"][-_MAX_LINES:]:
            value = _signed(row["balance_yen"]) if "balance_yen" in row else row["status"]
            lines.append(f"・{row['name']} {value}")
    return "\n".join(lines + _partial_note(data))


def compare(data: dict[str, Any]) -> str:
    lines = [
        data["condition"],
        f"{data['period_a']['period']} {data['a_yen']:,}円",
        f"{data['period_b']['period']} {data['b_yen']:,}円",
        f"差 {_signed(data['change_yen'])}",
    ]
    lines += [f"・{r['name']} {_signed(r['change_yen'])}" for r in data["groups"][:_MAX_LINES]]
    return "\n".join(lines + _partial_note(data["period_a"]) + _partial_note(data["period_b"]))


def search(data: dict[str, Any]) -> str:
    lines = [data["condition"], f"{data['transaction_count']}件"]
    if "expense_total_yen" in data:
        lines.append(f"支出の合計 {data['expense_total_yen']:,}円")
    if "income_total_yen" in data:
        lines.append(f"収入の合計 {data['income_total_yen']:,}円")
    lines += [
        f"・{t['date']} {t['store']} {t['amount_yen']:,}円" for t in data["transactions"][:_MAX_LINES]
    ]
    return "\n".join(lines + _partial_note(data))


def receipt_items(data: dict[str, Any]) -> str:
    lines = [data["condition"], f"合計 {data['total_yen']:,}円 ({data['item_count']}品)"]
    lines += [f"・{r['name']} {r['amount_yen']:,}円" for r in data["groups"][:_MAX_LINES]]
    if "not_in_statement_yen" in data:
        lines.append(f"※うち {data['not_in_statement_yen']:,}円 は、明細とまだつながっていない分です。")
    return "\n".join(lines + _partial_note(data))


def anomalies(data: dict[str, Any]) -> str:
    rows = data["unusually_high"]
    if not rows:
        return "\n".join([f"{data['month']} に、いつもより大きく増えた分類はありません。", *_partial_note(data)])
    lines = [f"{data['month']} に、いつもより大きく増えた分類"]
    lines += [f"・{r['name']} {r['amount_yen']:,}円 (いつもは {r['usual_average_yen']:,}円)" for r in rows]
    return "\n".join(lines + _partial_note(data))


def net_worth(data: dict[str, Any]) -> str:
    names = {"net_worth_yen": "純資産", "assets_yen": "資産", "liabilities_yen": "負債"}
    lines = [f"{name} {data[key]:,}円" for key, name in names.items() if key in data]
    return "\n".join([f"{data['as_of']} 時点", *lines])


def no_assets(period: str) -> str:
    return f"{period}\nこの期間の資産の残高はまだ取り込まれていません。ME の「資産推移」の CSV を送ってください。"


def asset_change(data: dict[str, Any]) -> str:
    lines = [
        f"{data['start_balance_date']} {data['start_yen']:,}円",
        f"{data['end_balance_date']} {data['end_yen']:,}円",
        f"資産の増減 {_signed(data['change_yen'])}",
    ]
    if "balance_yen" in data:
        lines.append(f"・収支 {_signed(data['balance_yen'])}")
        lines += [f"・{r['name']} {_signed(r['change_yen'])}" for r in data["other_factors"]]
        lines.append(f"・残り (投資の値動きなど) {_signed(data['rest_yen'])}")
        lines.append("大きな支出")
        lines += [f"・{t['date']} {t['store']} {t['amount_yen']:,}円" for t in data["large_expenses"]]
    lines.append("種類ごとの増減")
    lines += [f"・{r['name']} {_signed(r['change_yen'])}" for r in data["by_asset_type"]]
    return "\n".join(lines + _partial_note(data))
