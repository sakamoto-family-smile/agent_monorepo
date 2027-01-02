"""Advisory の再集計。

advisories の行は osv_records (と KEV) からいつでも作り直せる集約値で、手で更新しない。
KEV・EPSS は v_advisories ビューで都度結合するため、ここでは扱わない
(KEV だけに載っている CVE の Advisory を作るときを除く)。

深刻度は自分のレコードの CVSS (無ければ深刻度ラベル) で決め、どちらも無いときだけ
upstream (派生元) の Advisory 自身の深刻度を引き継ぐ。Chainguard・Wolfi の CVE なし
レコード (upstream が GHSA・GO) や、USN・DSA などのまとめ告知 (upstream が CVE) が対象。
引き継ぐのは 1 段だけで、upstream 側が引き継いだ値は使わない (循環しても値が残らない)。

FALLBACK_SOURCES の評価は、他の情報源に評価が無いときだけ使う。最大値で集計するので、
内容に関係なく高い点を付ける情報源が 1 つあると、全体がそこまで上がってしまう。
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass

from sqlalchemy import Connection, text

from ..common.timeutil import utc_now_iso
from .osv_record import is_cve

SUMMARY_PREFERENCE = ("GHSA", "PYSEC", "GO", "RUSTSEC", "CVE")
SEVERITY_ORDER = {"CRITICAL": 4, "HIGH": 3, "MEDIUM": 2, "MODERATE": 2, "LOW": 1}
# 他のどの情報源も Critical としないものを単独で Critical にする割合が、他の情報源より大幅に高い
FALLBACK_SOURCES = frozenset({"CLEANSTART"})
# OSV の malicious-packages (MAL-) は脆弱性ではなく悪性パッケージの報告で、CVSS を持たない
MALICIOUS_PREFIX = "MAL-"


@dataclass(frozen=True)
class AdvisoryState:
    advisory_id: str
    cves: tuple[str, ...]
    summary: str | None
    cvss_score: float | None
    cvss_vector: str | None
    severity: str | None
    published_at: str | None
    modified_at: str | None
    withdrawn: bool
    record_count: int
    affected_hash: str
    fixed_hash: str
    affected_purls: tuple[str, ...]
    kind: str = "vulnerability"  # vulnerability / malicious

    def comparable(self) -> dict[str, object]:
        """変化検知と履歴に残す値 (affected_purls は件数が多いので除く。kind は分類なので除く)。"""
        d = asdict(self)
        d.pop("affected_purls")
        d.pop("kind")
        d["cves"] = list(self.cves)
        return d


def severity_from_score(score: float | None) -> str | None:
    if score is None:
        return None
    if score >= 9.0:
        return "CRITICAL"
    if score >= 7.0:
        return "HIGH"
    if score >= 4.0:
        return "MEDIUM"
    return "LOW" if score > 0 else None


def _digest(items: list[str]) -> str:
    return hashlib.sha256("\n".join(sorted(items)).encode()).hexdigest()[:16]


def _pick_summary(rows: list[tuple[str, str | None]]) -> str | None:
    by_prefix = {p: s for p, s in rows if s}
    for prefix in SUMMARY_PREFERENCE:
        if prefix in by_prefix:
            return by_prefix[prefix]
    return next((s for _, s in rows if s), None)


def _max_label(labels: list[str | None]) -> str | None:
    known = [lbl.upper() for lbl in labels if lbl and lbl.upper() in SEVERITY_ORDER]
    if not known:
        return None
    top = max(known, key=SEVERITY_ORDER.__getitem__)
    return "MEDIUM" if top == "MODERATE" else top


@dataclass(frozen=True)
class Rating:
    """レコード 1 件の深刻度の評価。"""

    source: str  # db_prefix
    score: float | None
    vector: str | None
    label: str | None


def _trusted(ratings: list[Rating]) -> list[Rating]:
    """評価のあるもの。FALLBACK_SOURCES は、他に評価が無いときだけ含める。"""
    rated = [r for r in ratings if r.score is not None or (r.label or "").upper() in SEVERITY_ORDER]
    return [r for r in rated if r.source not in FALLBACK_SOURCES] or rated


def _severity_of(ratings: list[Rating]) -> str | None:
    """最大の CVSS を優先し、無ければラベルの最大。"""
    scores = [r.score for r in ratings if r.score is not None]
    return severity_from_score(max(scores) if scores else None) or _max_label([r.label for r in ratings])


# advisory_id のレコードが upstream に挙げる ID を、レコード ID としても Advisory ID (CVE 番号) としても引く
_UPSTREAM_RECORDS = text(
    """
    WITH ups AS (
      SELECT x.alias FROM record_aliases x JOIN osv_records r ON r.record_id = x.record_id
      WHERE r.advisory_id = :a AND x.relation = 'upstream'
    ), targets AS (
      SELECT alias AS advisory_id FROM ups
      UNION SELECT u.advisory_id FROM osv_records u JOIN ups ON u.record_id = ups.alias
    )
    SELECT t.db_prefix, t.cvss_score, t.cvss_vector, t.severity_label FROM osv_records t
    WHERE t.advisory_id IN (SELECT advisory_id FROM targets) AND t.advisory_id != :a
    """
)


def _upstream_severity(conn: Connection, advisory_id: str) -> str | None:
    return _severity_of(_trusted([Rating(*r) for r in conn.execute(_UPSTREAM_RECORDS, {"a": advisory_id}).all()]))


def mark_upstream_dependents(conn: Connection, advisory_id: str) -> None:
    """advisory_id を upstream に挙げている他の Advisory を再集計待ちに積む (深刻度の引き継ぎ用)。"""
    conn.execute(
        text(
            """
            INSERT OR IGNORE INTO advisories_dirty (advisory_id)
            SELECT DISTINCT r.advisory_id FROM record_aliases x
            JOIN osv_records r ON r.record_id = x.record_id
            WHERE x.relation = 'upstream' AND r.advisory_id != :a
              AND x.alias IN (SELECT :a UNION SELECT record_id FROM osv_records WHERE advisory_id = :a)
            """
        ),
        {"a": advisory_id},
    )


def _from_records(conn: Connection, advisory_id: str) -> AdvisoryState | None:
    recs = conn.execute(
        text(
            "SELECT record_id, db_prefix, summary, cvss_score, cvss_vector, severity_label, "
            "withdrawn, published_at, modified_at FROM osv_records WHERE advisory_id = :a"
        ),
        {"a": advisory_id},
    ).all()
    if not recs:
        return None
    ids = [r[0] for r in recs]
    aliases = conn.execute(
        text("SELECT x.alias FROM record_aliases x JOIN osv_records r ON r.record_id = x.record_id "
             "WHERE r.advisory_id = :a"),
        {"a": advisory_id},
    ).scalars().all()
    cves = sorted({i for i in [*ids, *aliases, advisory_id] if is_cve(i)})
    affected = conn.execute(
        text("SELECT f.ecosystem, f.name, f.purl, f.ranges_json, f.fixed_json, f.versions_json "
             "FROM record_affected f "
             "JOIN osv_records r ON r.record_id = f.record_id WHERE r.advisory_id = :a"),
        {"a": advisory_id},
    ).all()
    pkgs = sorted({purl or f"{eco}:{name}" for eco, name, purl, _, _, _ in affected})
    fixed = [f"{eco}:{name}@{v}" for eco, name, _, _, fx, _ in affected for v in json.loads(fx)]
    ratings = _trusted([Rating(r[1], r[3], r[4], r[5]) for r in recs])
    scored = [(r.score, r.vector) for r in ratings if r.score is not None]
    score, vector = max(scored, key=lambda t: t[0]) if scored else (None, None)
    severity = _severity_of(ratings) or _upstream_severity(conn, advisory_id)
    published = [r[7] for r in recs if r[7]]
    modified = [r[8] for r in recs if r[8]]
    return AdvisoryState(
        advisory_id=advisory_id,
        cves=tuple(cves),
        summary=_pick_summary([(r[1], r[2]) for r in recs]),
        cvss_score=score,
        cvss_vector=vector,
        severity=severity,
        published_at=min(published) if published else None,
        modified_at=max(modified) if modified else None,
        withdrawn=all(bool(r[6]) for r in recs),
        record_count=len(recs),
        affected_hash=_digest([
            f"{eco}:{name}:{rng}" + (f":{vers}" if vers else "") for eco, name, _, rng, _, vers in affected
        ]),
        fixed_hash=_digest(fixed),
        affected_purls=tuple(pkgs),
        kind="malicious" if any(i.startswith(MALICIOUS_PREFIX) for i in ids) else "vulnerability",
    )


def _from_kev(conn: Connection, advisory_id: str) -> AdvisoryState | None:
    """OSV に載っておらず KEV だけにある CVE (主に製品の脆弱性) の Advisory。"""
    if not is_cve(advisory_id):
        return None
    row = conn.execute(
        text("SELECT name, date_added FROM kev_entries WHERE cve = :c"), {"c": advisory_id}
    ).first()
    if row is None:
        return None
    return AdvisoryState(
        advisory_id, (advisory_id,), row[0], None, None, None, row[1], row[1], False, 0,
        _digest([]), _digest([]), (),
    )


def compute_state(conn: Connection, advisory_id: str) -> AdvisoryState | None:
    return _from_records(conn, advisory_id) or _from_kev(conn, advisory_id)


def load_state(conn: Connection, advisory_id: str) -> dict[str, object] | None:
    row = conn.execute(
        text("SELECT advisory_id, cves_json, summary, cvss_score, cvss_vector, severity, "
             "published_at, modified_at, withdrawn, record_count, affected_hash, fixed_hash "
             "FROM advisories WHERE advisory_id = :a"),
        {"a": advisory_id},
    ).first()
    if row is None:
        return None
    return {
        "advisory_id": row[0], "cves": json.loads(row[1]), "summary": row[2],
        "cvss_score": row[3], "cvss_vector": row[4], "severity": row[5],
        "published_at": row[6], "modified_at": row[7], "withdrawn": bool(row[8]),
        "record_count": row[9], "affected_hash": row[10], "fixed_hash": row[11],
    }


def save_state(conn: Connection, state: AdvisoryState) -> None:
    now = utc_now_iso()
    conn.execute(
        text(
            """
            INSERT INTO advisories (advisory_id, kind, cves_json, summary, cvss_score, cvss_vector,
              severity, published_at, modified_at, withdrawn, record_count, affected_hash,
              fixed_hash, first_seen_at, updated_at)
            VALUES (:advisory_id, :kind, :cves, :summary, :cvss_score, :cvss_vector,
              :severity, :published_at, :modified_at, :withdrawn, :record_count, :affected_hash,
              :fixed_hash, :now, :now)
            ON CONFLICT(advisory_id) DO UPDATE SET kind = excluded.kind, cves_json = excluded.cves_json,
              summary = excluded.summary, cvss_score = excluded.cvss_score,
              cvss_vector = excluded.cvss_vector, severity = excluded.severity,
              published_at = excluded.published_at, modified_at = excluded.modified_at,
              withdrawn = excluded.withdrawn, record_count = excluded.record_count,
              affected_hash = excluded.affected_hash, fixed_hash = excluded.fixed_hash,
              updated_at = excluded.updated_at
            """
        ),
        {**state.comparable(), "kind": state.kind, "cves": json.dumps(list(state.cves)), "now": now},
    )
    conn.execute(text("DELETE FROM advisory_cves WHERE advisory_id = :a"), {"a": state.advisory_id})
    if state.cves:
        conn.execute(
            text("INSERT INTO advisory_cves (advisory_id, cve) VALUES (:a, :c)"),
            [{"a": state.advisory_id, "c": c} for c in state.cves],
        )


def delete_state(conn: Connection, advisory_id: str) -> None:
    conn.execute(text("DELETE FROM advisory_cves WHERE advisory_id = :a"), {"a": advisory_id})
    conn.execute(text("DELETE FROM advisories WHERE advisory_id = :a"), {"a": advisory_id})
