"""仮想売買の設定 (PROPOSAL-0019 §4.11)。既定は無効 (``EVAL_SIM_ENABLED``)。"""

from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class SimSettings:
    enabled: bool = False
    capital: float = 1_000_000.0  # パネルの元本 (円)
    user_notional: float = 100_000.0  # 利用者の分析 1 件あたりの金額 (円)
    cost_bps: float = 10.0  # 片道の売買の費用 (スプレッドと値の滑り)
    short_fee: float = 0.0115  # 空売りの貸株料 (年率)
    lot: int = 1  # 株数の単位 (100 にすると単元株で計算する)
    random_n: int = 1000  # でたらめな判断の回数

    @classmethod
    def from_env(cls) -> SimSettings:
        env = os.environ.get
        return cls(
            enabled=env("EVAL_SIM_ENABLED", "").strip().lower() in ("1", "true", "yes", "on"),
            capital=float(env("EVAL_SIM_CAPITAL") or cls.capital),
            user_notional=float(env("EVAL_SIM_USER_NOTIONAL") or cls.user_notional),
            cost_bps=float(env("EVAL_SIM_COST_BPS") or cls.cost_bps),
            short_fee=float(env("EVAL_SIM_SHORT_FEE") or cls.short_fee),
            lot=int(env("EVAL_SIM_LOT") or cls.lot),
            random_n=int(env("EVAL_SIM_RANDOM_N") or cls.random_n),
        )
