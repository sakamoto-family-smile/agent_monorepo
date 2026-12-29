"""1 回の収集の結果 (``data/host/snapshots/<時刻>.json``)。"""
from __future__ import annotations

import os
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal, Self

from pydantic import BaseModel, ConfigDict, model_validator

from ..common.timeutil import parse_iso, utc_now

FORMAT = "security-platform/host-snapshot@1"
_FILE_NAME = re.compile(r"^\d{8}T\d{6}Z\.json$")


class Item(BaseModel):
    """調べた 1 項目。``unknown`` は調べられなかったことを表し、問題が無いという意味ではない。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    subject: str | None = None  # 対象が複数ある項目の対象 (コンテナ名など)
    status: Literal["ok", "unknown"]
    value: dict[str, Any] | None = None
    reason: str | None = None

    @model_validator(mode="after")
    def _value_or_reason(self) -> Self:
        if self.status == "ok" and (self.value is None or self.reason is not None):
            raise ValueError("ok には value だけが要ります")
        if self.status == "unknown" and (self.value is not None or not self.reason):
            raise ValueError("unknown には reason だけが要ります")
        return self


class Snapshot(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    format: Literal["security-platform/host-snapshot@1"] = FORMAT
    host: str
    collected_at: str
    items: list[Item]

    @property
    def unknown(self) -> list[Item]:
        return [i for i in self.items if i.status == "unknown"]


def write_snapshot(directory: Path, snapshot: Snapshot) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{parse_iso(snapshot.collected_at):%Y%m%dT%H%M%SZ}.json"
    tmp = path.with_name(f".{path.name}.tmp")
    # Mac の設定や公開口の一覧は攻撃の手がかりになるので、最初から本人だけが読める権限で作る
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(snapshot.model_dump_json(indent=1))
    tmp.replace(path)
    return path


def read_snapshot(path: Path) -> Snapshot:
    return Snapshot.model_validate_json(path.read_text(encoding="utf-8"))


def list_snapshots(directory: Path) -> list[Path]:
    """古い順。"""
    if not directory.is_dir():
        return []
    return sorted(p for p in directory.iterdir() if _FILE_NAME.match(p.name))


def snapshot_time(path: Path) -> datetime:
    return datetime.strptime(path.name, "%Y%m%dT%H%M%SZ.json").replace(tzinfo=utc_now().tzinfo)


def prune_snapshots(directory: Path, keep: timedelta, now: datetime) -> int:
    old = [p for p in list_snapshots(directory) if now - snapshot_time(p) > keep]
    for path in old:
        path.unlink(missing_ok=True)
    return len(old)
