"""資産台帳 config/services.yaml の読み込みと検証。

detection が照合のたびに読み、detection.db の services に写す。
"""
from __future__ import annotations

import re
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, field_validator, model_validator

SERVICES_PATH = Path(__file__).resolve().parents[2] / "config" / "services.yaml"


class ImageRef(BaseModel):
    """本番で動いているコンテナイメージの取り出し元 (Cloud Run のサービスかジョブのどちらか)。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    cloud_run: str | None = None
    cloud_run_job: str | None = None
    region: str = "asia-northeast1"

    @model_validator(mode="after")
    def _exactly_one(self) -> ImageRef:
        if (self.cloud_run is None) == (self.cloud_run_job is None):
            raise ValueError("images: cloud_run か cloud_run_job のどちらか 1 つを指定する")
        return self

    @property
    def key(self) -> str:
        """SBOM の置き場所と照合結果で使う識別子 (例: ``cloud_run:stock-analysis-line``)。"""
        if self.cloud_run is not None:
            return f"cloud_run:{self.cloud_run}"
        return f"cloud_run_job:{self.cloud_run_job}"


_CONTAINER_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_.-]*/(\*|[a-z0-9][a-z0-9_.-]*)$")


class Service(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    path: str
    exposure: Literal["external", "internal", "none"]
    deployed: bool
    lockfiles: tuple[str, ...] = ()
    images: tuple[ImageRef, ...] = ()
    # Mac mini で動かすコンテナ (compose の <プロジェクト>/<サービス>。サービスは * で全部)
    containers: tuple[str, ...] = ()
    # 決まった時間だけ動くコンテナのイメージ (手元のタグ)。動いていないときも調べる
    local_images: tuple[str, ...] = ()
    auto_remediation: bool = False
    # host: 開発 PC (services.yaml には書かない。data/sbom/hosts/ の一覧から照合のたびに作る)
    kind: Literal["service", "host"] = "service"

    @field_validator("path")
    @classmethod
    def _relative_dir(cls, v: str) -> str:
        if v.startswith("/") or ".." in Path(v).parts:
            raise ValueError("path must be relative to the monorepo root")
        return v if v.endswith("/") else f"{v}/"

    @field_validator("containers")
    @classmethod
    def _container_patterns(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        for pattern in v:
            if not _CONTAINER_PATTERN.match(pattern):
                raise ValueError(f"containers: <プロジェクト>/<サービス> の形で書く ({pattern})")
        return v

    def owns(self, ref: str) -> bool:
        """``ref`` (running.py が付ける <プロジェクト>/<サービス> か local:<タグ>) がこのサービスのものか。"""
        return any(fnmatchcase(ref, p) for p in self.containers) or ref in {f"local:{t}" for t in self.local_images}


def load_services(path: Path = SERVICES_PATH) -> list[Service]:
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    services = [Service(**s) for s in data.get("services") or []]
    ids = [s.id for s in services]
    dupes = sorted({i for i in ids if ids.count(i) > 1})
    if dupes:
        raise ValueError(f"duplicate service ids: {dupes}")
    return services
