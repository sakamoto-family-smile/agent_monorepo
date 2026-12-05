"""戦略の定義の読み込みと、版の確認 (PROPOSAL-0019 §3.2「判断の記録を先に固定する」)。

定義は ``llm_eval/resources/sim_strategies.json``。起動のたびに `sim_strategies` に登録し、
中身が変わったのに版が同じなら止める (結果を見てから戦略を変えて、同じ版のまま数えるのを防ぐ)。
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from importlib import resources
from typing import Any

from sqlalchemy import insert, select
from sqlalchemy.engine import Engine

from llm_eval.sim.db import ensure_tables, sim_strategies
from llm_eval.sim.engine import Strategy

KINDS = ("long_only", "long_short", "equal", "topix")
# panel / user / funnel はレポート、screen_s1 / screen_s2 は多段の絞り込みの段 1・2 の上位 (PROPOSAL-0020 PR5)
SCOPES = ("panel", "user", "funnel", "screen_s1", "screen_s2")


class StrategyVersionError(RuntimeError):
    """定義が変わったのに版が同じ。"""


def load_definitions(raw: str | None = None) -> list[dict[str, Any]]:
    if raw is None:
        raw = resources.files("llm_eval.resources").joinpath("sim_strategies.json").read_text(encoding="utf-8")
    items = json.loads(raw)["strategies"]
    seen = set()
    for d in items:
        if d["kind"] not in KINDS:
            raise ValueError(f"unknown strategy kind: {d['kind']}")
        if not set(d["scopes"]) <= set(SCOPES):
            raise ValueError(f"unknown scope in {d['name']}: {d['scopes']}")
        key = (d["name"], int(d["version"]))
        if key in seen:
            raise ValueError(f"duplicate strategy: {key}")
        seen.add(key)
    return items


def digest(definition: dict[str, Any]) -> str:
    """計算に効く項目だけのハッシュ (説明文を直しても版は変わらない)。"""
    body = {k: definition.get(k) for k in ("name", "version", "kind", "weights", "scopes")}
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:16]


def register(engine: Engine, definitions: list[dict[str, Any]], now: datetime | None = None) -> dict:
    """未登録の版を登録し、版ごとの登録日時を返す。中身が変わって版が同じなら StrategyVersionError。"""
    ensure_tables(engine)
    now = now or datetime.now(UTC)
    out: dict[tuple[str, int], datetime] = {}
    with engine.begin() as conn:
        for d in definitions:
            key = (d["name"], int(d["version"]))
            row = conn.execute(
                select(sim_strategies).where(
                    sim_strategies.c.name == key[0], sim_strategies.c.version == key[1]
                )
            ).first()
            h = digest(d)
            if row is None:
                conn.execute(
                    insert(sim_strategies).values(
                        name=key[0],
                        version=key[1],
                        definition=json.dumps(d, ensure_ascii=False, sort_keys=True),
                        digest=h,
                        registered_at=now,
                    )
                )
                out[key] = now
            elif row.digest != h:
                raise StrategyVersionError(
                    f"strategy {key[0]} v{key[1]} changed without a version bump; raise its version"
                )
            else:
                at = row.registered_at
                out[key] = at if at.tzinfo else at.replace(tzinfo=UTC)
    return out


def to_strategy(d: dict[str, Any]) -> Strategy:
    return Strategy(
        name=d["name"],
        version=int(d["version"]),
        kind=d["kind"],
        weights={k: float(v) for k, v in (d.get("weights") or {}).items()},
        scopes=tuple(d["scopes"]),
    )
