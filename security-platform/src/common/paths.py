"""data/ 配下のレイアウト。

生データ・運用 DB・分析 DB・イベントログの置き場所を 1 か所で決める。
サブシステムはパスを直書きせず、必ずここから取る。
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from ..config import settings

DB_NAMES: tuple[str, ...] = ("intel", "detection", "remediation", "notify")


@dataclass(frozen=True)
class DataPaths:
    root: Path

    @property
    def raw_dir(self) -> Path:
        return self.root / "raw"

    @property
    def events_dir(self) -> Path:
        return self.root / "events"

    @property
    def osv_db_dir(self) -> Path:
        """osv-scanner のオフライン DB (``<dir>/osv-scanner/<ecosystem>/all.zip``)。"""
        return self.root / "osv-db"

    @property
    def sbom_images_dir(self) -> Path:
        """本番イメージの SBOM (``make detection-images`` が作る。<service_id>.json と blobs/)。"""
        return self.root / "sbom" / "images"

    @property
    def sbom_hosts_dir(self) -> Path:
        """開発 PC のツール一覧 (``make detection-host`` が作る。<host_id>.json)。"""
        return self.root / "sbom" / "hosts"

    @property
    def host_snapshots_dir(self) -> Path:
        """Mac とコンテナの状態 (``make host-check`` が作る。<時刻>.json)。"""
        return self.root / "host" / "snapshots"

    @property
    def llm_dir(self) -> Path:
        """L4 の記事の抽出 (intel が in/ に書き、extractor が out/ に書く。state/ は extractor の状態)。"""
        return self.root / "llm"

    @property
    def remediation_dir(self) -> Path:
        """B 自動改修 (remediation が書く)。main は origin/main の写し (snapshots/<sha> へのリンク)。"""
        return self.root / "remediation"

    @property
    def main_mirror_dir(self) -> Path:
        """origin/main の写し。detection はこのモノレポを照合する (手元の作業コピーではなく)。"""
        return self.remediation_dir / "main"

    @property
    def duckdb_path(self) -> Path:
        return self.root / "security.duckdb"

    def sqlite_path(self, name: str) -> Path:
        if name not in DB_NAMES:
            raise ValueError(f"unknown database: {name}")
        return self.root / f"{name}.db"

    def ensure(self) -> None:
        for d in (self.root, self.raw_dir, self.events_dir, self.osv_db_dir, self.sbom_images_dir,
                  self.sbom_hosts_dir, self.host_snapshots_dir, self.llm_dir / "in", self.llm_dir / "out", self.llm_dir / "state",
                  self.remediation_dir / "jobs" / "in", self.remediation_dir / "jobs" / "out"):
            d.mkdir(parents=True, exist_ok=True)


def default_paths() -> DataPaths:
    return DataPaths(Path(settings.data_dir))
