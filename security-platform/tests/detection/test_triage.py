"""優先度の判定のテスト。"""
from __future__ import annotations

from src.common.services import Service
from src.detection.lockfiles import Component
from src.detection.matcher import AdvisoryInfo
from src.detection.triage import triage

PROD = Service(id="api", path="api/", exposure="external", deployed=True)
IDLE = Service(id="tool", path="tool/", exposure="none", deployed=False)


def adv(**kw) -> AdvisoryInfo:
    base = {"advisory_id": "X", "kind": "vulnerability", "summary": None, "severity": None,
            "cvss_score": None, "kev": False, "epss": None, "cves": ()}
    return AdvisoryInfo(**(base | kw))


def comp(scope: str = "runtime") -> Component:
    return Component("PyPI", "lib", "1.0", "pkg:pypi/lib@1.0", True, scope)  # type: ignore[arg-type]


def test_base_priorities():
    assert triage(adv(kind="malicious"), comp(), PROD).priority == "P1"
    assert triage(adv(kev=True, severity="LOW"), comp(), PROD).priority == "P1"
    assert triage(adv(severity="CRITICAL"), comp(), PROD).priority == "P2"
    assert triage(adv(severity="MEDIUM", epss=0.33), comp(), PROD).priority == "P2"
    assert triage(adv(severity="HIGH"), comp(), PROD).priority == "P3"
    assert triage(adv(severity="MEDIUM"), comp(), PROD).priority == "P4"
    assert triage(adv(), comp(), PROD).reasons == ("深刻度 なし",)


def test_context_lowers_one_step_but_not_p1():
    assert triage(adv(severity="CRITICAL"), comp("dev"), PROD).priority == "P3"
    assert triage(adv(severity="CRITICAL"), comp("dev"), IDLE).priority == "P3"  # 重ねて下げない
    assert triage(adv(severity="HIGH"), comp(), IDLE).priority == "P4"
    assert triage(adv(severity="LOW"), comp("dev"), PROD).priority == "P4"
    assert triage(adv(kind="malicious"), comp("dev"), IDLE).priority == "P1"
    assert triage(adv(kev=True), comp(), IDLE).priority == "P1"


def test_private_service_is_lowered_even_if_deployed():
    private = Service(id="db", path="db/", exposure="none", deployed=True)
    t = triage(adv(severity="CRITICAL"), comp(), private)
    assert (t.priority, t.reasons) == ("P3", ("深刻度 Critical", "非公開のサービス (1 段下げ)"))
    assert triage(adv(kev=True), comp(), private).priority == "P1"


def test_debian_without_fix_is_p4_unless_p1():
    deb = Component("Debian:12", "curl", "7.88.1-10", "pkg:deb/debian/curl@7.88.1-10?distro=debian-12", False,
                    "runtime")
    t = triage(adv(severity="CRITICAL"), deb, PROD)
    assert (t.priority, t.reasons) == ("P4", ("深刻度 Critical", "配布元で未修正 (P4 に下げる)"))
    assert triage(adv(severity="CRITICAL"), deb, PROD, "7.88.1-11").priority == "P2"
    assert triage(adv(kev=True), deb, PROD).priority == "P1"
    assert triage(adv(severity="LOW"), deb, PROD).reasons == ("深刻度 Low",)
    assert triage(adv(severity="CRITICAL"), comp(), PROD).priority == "P2"  # 言語パッケージは対象外
