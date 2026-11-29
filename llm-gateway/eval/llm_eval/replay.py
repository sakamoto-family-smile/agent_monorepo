"""再実行の判断の一致率 (PROPOSAL-0018 §4.4 の「モデル側」)。

エージェントは固定パネルのうち 5 銘柄について、ある週の入力を保存し、毎週その入力のまま分析し直す
(run_kind=replay、`input_status.snapshot_id` が保存した入力の識別子)。入力が同じなので、
同じ入力での前回の再実行と判断が変わったら、モデルかプロンプトの変化を疑う。

1 週は 5 件しかないので、直近 4 週の比べた組をまとめて見る。変わった割合が 40% を超えたら知らせる。
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from itertools import pairwise
from typing import Any

from llm_eval.weekly import CheckRow

WINDOW_WEEKS = 4
MIN_PAIRS = 5
CHANGE_ALERT = 0.4


def replay_pairs(snaps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """同じ入力の再実行を古い順に並べ、隣り合う 2 件の組を作る。"""
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for s in snaps:
        sid = (s.get("input_status") or {}).get("snapshot_id")
        if s.get("run_kind") == "replay" and sid and s.get("stance"):
            groups[sid].append(s)
    pairs = []
    for sid, rows in groups.items():
        rows = sorted(rows, key=lambda r: r["report_id"])
        for prev, cur in pairwise(rows):
            pairs.append(
                {
                    "snapshot_id": sid,
                    "ticker": cur["ticker"],
                    "day": cur["day"],
                    "from": prev["stance"],
                    "to": cur["stance"],
                    "changed": prev["stance"] != cur["stance"],
                    "prompt_changed": prev.get("prompt_version") != cur.get("prompt_version"),
                    "model_changed": prev.get("llm_model") != cur.get("llm_model"),
                }
            )
    return pairs


def replay_checks(snaps: list[dict[str, Any]], today: date) -> list[CheckRow]:
    """直近 4 週の再実行で、同じ入力の前回と判断が変わった割合。"""
    start = today - timedelta(weeks=WINDOW_WEEKS)
    pairs = [p for p in replay_pairs(snaps) if start < p["day"] <= today]
    n = len(pairs)
    changed = [p for p in pairs if p["changed"]]
    rate = len(changed) / n if n else None
    enough = n >= MIN_PAIRS
    detail = {
        "insufficient": not enough,
        "changed": [
            {"ticker": p["ticker"], "from": p["from"], "to": p["to"], "day": p["day"].isoformat(),
             "prompt_changed": p["prompt_changed"], "model_changed": p["model_changed"]}
            for p in changed
        ],
    }
    alert = enough and rate is not None and rate > CHANGE_ALERT
    return [CheckRow("replay_change", "replay", rate, n, alert, detail)]
