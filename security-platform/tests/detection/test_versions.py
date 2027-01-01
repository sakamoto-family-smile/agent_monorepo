"""影響範囲の評価のテスト。"""
from __future__ import annotations

import pytest

from src.detection.versions import (
    in_range,
    is_affected,
    is_supported,
    osv_ecosystems,
    smallest_fix_above,
    version_key,
)


def eco(*events: dict[str, str], type_: str = "ECOSYSTEM") -> dict:
    return {"type": type_, "events": list(events)}


@pytest.mark.parametrize(("version", "expected"), [
    ("1.0.0", True), ("2.4.2", True), ("2.4.3", False), ("3.0", False), ("2.4.3rc1", True),
])
def test_pypi_introduced_fixed(version, expected):
    assert in_range("PyPI", version, eco({"introduced": "0"}, {"fixed": "2.4.3"})) is expected


def test_multiple_windows_and_last_affected():
    rng = eco({"introduced": "1.0"}, {"fixed": "1.2"}, {"introduced": "2.0"}, {"last_affected": "2.1"})
    assert [in_range("PyPI", v, rng) for v in ("0.9", "1.1", "1.2", "2.0.5", "2.1", "2.2")] == [
        False, True, False, True, True, False,
    ]


@pytest.mark.parametrize(("version", "expected"), [
    ("4.17.20", True), ("4.17.21", False), ("4.17.21-beta.1", True), ("5.0.0-0", False),
])
def test_npm_semver_with_prerelease(version, expected):
    rng = eco({"introduced": "0"}, {"fixed": "4.17.21"}, type_="SEMVER")
    assert in_range("npm", version, rng) is expected


def test_unevaluable_range_and_versions_list():
    git = {"type": "GIT", "repo": "x", "events": [{"introduced": "abc"}]}
    assert in_range("PyPI", "1.0", git) is None
    assert is_affected("PyPI", "1.0", [git], []) is None
    assert is_affected("npm", "1.0.1", [], ["1.0.0", "1.0.1"]) is True
    assert is_affected("npm", "1.0.2", [], ["1.0.0", "1.0.1"]) is False
    assert is_affected("PyPI", "1.0", [], ["1.0.0"]) is True  # PEP 440 では 1.0 == 1.0.0
    assert is_affected("PyPI", "not a version", [eco({"introduced": "0"})], []) is None


def test_smallest_fix_above():
    assert smallest_fix_above("PyPI", "2.4.0", ["2.3.9", "3.0", "2.4.3"]) == "2.4.3"
    assert smallest_fix_above("PyPI", "3.1", ["2.4.3", "3.0"]) is None


@pytest.mark.parametrize(("a", "b", "expected"), [
    ("1.0", "1.0", 0),
    ("1.0~rc1", "1.0", -1),           # ~ は正式版より前
    ("1.0", "1.0+b1", -1),
    ("1:1.0", "2.0", 1),              # epoch が最優先
    ("3.0.22-1~deb12u2", "3.0.22-1~deb12u1", 1),
    ("3.0.22-1~deb12u2", "3.0.22-1", -1),
    ("2.36-9+deb12u14", "2.36-9+deb12u13", 1),
    ("7.88.1-10+deb12u14", "7.88.1-10+deb12u5", 1),  # 数字の部分は数値で比べる
    ("1.0a", "1.0+", -1),             # 英字は記号より前
    ("1.0-1", "1.0", 1),
    ("1.002", "1.2", 0),
])
def test_debian_version_order(a, b, expected):
    ka, kb = version_key("Debian:12", a), version_key("Debian:12", b)
    assert ((ka > kb) - (ka < kb)) == expected


def test_debian_and_bitnami_ranges():
    deb = [{"type": "ECOSYSTEM", "events": [{"introduced": "0"}, {"fixed": "3.0.22-1~deb12u2"}]}]
    assert is_affected("Debian:12", "3.0.22-1~deb12u1", deb, []) is True
    assert is_affected("Debian:12", "3.0.22-1~deb12u2", deb, []) is False
    assert is_affected("Debian:12", "1:0.1", deb, []) is False
    assert smallest_fix_above("Debian:12", "1.0-1", ["0.9", "1.0-2", "1:0.1"]) == "1.0-2"
    node = [{"type": "SEMVER", "events": [{"introduced": "0"}, {"fixed": "22.23.2"},
                                          {"introduced": "23.0.0"}, {"fixed": "24.18.1"}]}]
    assert is_affected("Bitnami", "24.18.0", node, []) is True
    assert is_affected("Bitnami", "24.22.1", node, []) is False
    for supported in ("Debian:13", "Ubuntu:24.04:LTS", "Alpine:v3.22", "Wolfi", "Red Hat:9", "Go", "Bitnami"):
        assert is_supported(supported)
    assert not is_supported("Packagist")


def order(ecosystem: str, a: str, b: str) -> int:
    ka, kb = version_key(ecosystem, a), version_key(ecosystem, b)
    return (ka > kb) - (ka < kb)


@pytest.mark.parametrize(("a", "b", "expected"), [
    ("1.2.3-r0", "1.2.3-r0", 0),
    ("1.2.3-r10", "1.2.3-r9", 1),
    ("1.10-r0", "1.9-r0", 1),
    ("1.2-r5", "1.2.0-r0", -1),       # 桁が多い方が後
    ("1.05", "1.1", -1),              # 0 から始まる 2 つ目以降の数字は小数のように比べる
    ("3.0_rc1-r0", "3.0-r0", -1),
    ("3.0_alpha2", "3.0_beta1", -1),
    ("3.0_p1-r0", "3.0-r9", 1),
    ("3.13.18_git20261030-r0", "3.13.18-r2", 1),
    ("1.1.1w-r0", "1.1.1k-r9", 1),
    ("1.1.1a", "1.1.1", 1),
])
def test_apk_version_order(a, b, expected):
    assert order("Alpine:v3.22", a, b) == expected
    assert order("Alpine:v3.22", b, a) == -expected


@pytest.mark.parametrize(("a", "b", "expected"), [
    ("2.34-283.el9_8", "2.34-100.el9", 1),
    ("1:1.0-1", "2.0-1", 1),          # epoch が最優先。書いていなければ 0
    ("0:2.0-1", "2.0-1", 0),
    ("1.0~rc1-1", "1.0-1", -1),
    ("1.0^git1-1", "1.0-1", 1),
    ("1.0^git1-1", "1.0.1-1", -1),
    ("1.0a-1", "1.0.1-1", -1),        # 数字は英字より後
    ("1.010-1", "1.10-1", 0),
    ("60.el9_2.7", "60.el9", 1),
])
def test_rpm_version_order(a, b, expected):
    assert order("Red Hat:9", a, b) == expected
    assert order("Red Hat:9", b, a) == -expected


def test_os_ranges():
    never = [eco({"introduced": "1.0.2"}, {"fixed": "0"})]  # Alpine: 影響を受けたことが無い
    assert is_affected("Alpine:v3.22", "3.5.4-r0", never, []) is False
    fixed = [eco({"introduced": "0"}, {"fixed": "1:3.0.1-43.el9_0"})]
    assert is_affected("Red Hat:9", "1:3.0.1-41.el9_0", fixed, []) is True
    assert is_affected("Red Hat:9", "1:3.5.8-2.el9_8", fixed, []) is False
    assert is_affected("Wolfi", "not a version", [eco({"introduced": "0"}, {"fixed": "1.0-r0"})], []) is None
    go = [eco({"introduced": "1.26.0-0"}, {"fixed": "1.26.3"}, type_="SEMVER")]
    assert is_affected("Go", "v1.26.1", go, []) is True
    assert is_affected("Go", "1.25.9", go, []) is False


@pytest.mark.parametrize(("version", "fixed", "expected"), [
    ("1:24.1.0-1.module+el9+1+a", "1:24.2.0-1.module+el9+2+b", True),
    ("1:24.1.0-1.module+el9+1+a", "1:26.1.0-1.module+el9+2+b", False),  # 別の系列の更新
    ("1:16.1.0-1.el9", "1:18.1.0-1.module+el9+2+b", False),             # モジュールでない版とは別物
])
def test_redhat_module_streams(version, fixed, expected):
    assert is_affected("Red Hat:9", version, [eco({"introduced": "0"}, {"fixed": fixed})], []) is expected


def test_redhat_reads_both_channels():
    assert osv_ecosystems("Red Hat:9") == (
        "Red Hat:enterprise_linux:9::baseos", "Red Hat:enterprise_linux:9::appstream")
    assert osv_ecosystems("Wolfi") == ("Wolfi",)
