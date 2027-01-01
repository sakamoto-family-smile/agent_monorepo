"""OSV の影響範囲 (ranges / versions) とパッケージのバージョンの比較。

対応するエコシステム:
- PyPI (PEP 440)・npm (SemVer): lockfile とイメージ内のライブラリ
- crates.io・Go (SemVer): イメージ内の実行ファイルに埋め込まれたライブラリ
- Debian:<版>・Ubuntu:<版> (dpkg の比較規則): イメージの OS パッケージ
- Alpine:<版>・Wolfi・Chainguard (apk の比較規則): 同上
- Red Hat:<メジャー版> (rpm の比較規則): 同上。OSV では baseos・appstream に分かれているので、両方を引く
- Bitnami (SemVer): イメージの実行環境 (Python・Node.js 本体)。Bitnami の Advisory は
  上流のバージョン番号で範囲を持つので、公式イメージの /usr/local の本体と比べられる
- VSCode / VSCode:<マーケットプレイス> (SemVer): 開発 PC のエディタ拡張 (host_inventory.py)。
  VS Code は ``VSCode``、Open VSX から入れるエディタ (Cursor など) は ``VSCode:https://open-vsx.org``
比べられないもの (未対応のエコシステム・解釈できないバージョン) は ``None`` を返し、呼び出し側で数える。
範囲の評価は OSV スキーマの手順に従う: イベントをバージョン順に並べ、
introduced で影響あり、fixed で影響なし、last_affected を超えたら影響なしにする。
"""
from __future__ import annotations

import re
from functools import total_ordering
from typing import Any

from packaging.version import InvalidVersion, Version

SEMVER_ECOSYSTEMS = frozenset({"npm", "Bitnami", "Go", "crates.io"})
DPKG_PREFIXES = ("Debian:", "Ubuntu:")
APK_PREFIXES = ("Alpine:", "Wolfi", "Chainguard")
REDHAT_PREFIX = "Red Hat:"
OS_PREFIXES = (*DPKG_PREFIXES, *APK_PREFIXES, REDHAT_PREFIX)
VSCODE = "VSCode"
OPEN_VSX = "VSCode:https://open-vsx.org"
EVALUABLE_RANGE_TYPES = frozenset({"ECOSYSTEM", "SEMVER"})

_SEMVER = re.compile(
    r"^v?(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?(?:\+[0-9A-Za-z-.]+)?$"
)


@total_ordering
class _Min:
    """introduced: "0" (最初のバージョンから影響あり) を表す最小値。"""

    def __eq__(self, other: object) -> bool:
        return isinstance(other, _Min)

    def __lt__(self, other: object) -> bool:
        return not isinstance(other, _Min)

    def __hash__(self) -> int:
        return 0


MIN = _Min()


def is_vscode(ecosystem: str) -> bool:
    return ecosystem == VSCODE or ecosystem.startswith(f"{VSCODE}:")


def _is_semver(ecosystem: str) -> bool:
    return ecosystem in SEMVER_ECOSYSTEMS or is_vscode(ecosystem)


def is_os(ecosystem: str) -> bool:
    """OS のパッケージか (修正版は配布元が出すのを待つしかない)。"""
    return ecosystem.startswith(OS_PREFIXES)


def is_supported(ecosystem: str) -> bool:
    return ecosystem == "PyPI" or _is_semver(ecosystem) or is_os(ecosystem)


def osv_ecosystems(ecosystem: str) -> tuple[str, ...]:
    """OSV でのエコシステム名。Red Hat だけは配布チャンネルごとに分かれている。"""
    if ecosystem.startswith(REDHAT_PREFIX):
        major = ecosystem.removeprefix(REDHAT_PREFIX)
        return tuple(f"Red Hat:enterprise_linux:{major}::{repo}" for repo in ("baseos", "appstream"))
    return (ecosystem,)


def _dpkg_order(c: str) -> int:
    # dpkg の verrevcmp: "~" は終端より前、英字は記号より前
    if c == "~":
        return -1
    if c.isalpha():
        return ord(c)
    return ord(c) + 256


def _dpkg_part_cmp(a: str, b: str) -> int:
    """upstream_version / debian_revision どうしの比較 (dpkg の verrevcmp)。"""
    i = j = 0
    while i < len(a) or j < len(b):
        while (i < len(a) and not a[i].isdigit()) or (j < len(b) and not b[j].isdigit()):
            ac = _dpkg_order(a[i]) if i < len(a) and not a[i].isdigit() else 0
            bc = _dpkg_order(b[j]) if j < len(b) and not b[j].isdigit() else 0
            if ac != bc:
                return -1 if ac < bc else 1
            i += 1
            j += 1
        while i < len(a) and a[i] == "0":
            i += 1
        while j < len(b) and b[j] == "0":
            j += 1
        first_diff = 0
        while i < len(a) and a[i].isdigit() and j < len(b) and b[j].isdigit():
            if not first_diff:
                first_diff = ord(a[i]) - ord(b[j])
            i += 1
            j += 1
        if i < len(a) and a[i].isdigit():
            return 1
        if j < len(b) and b[j].isdigit():
            return -1
        if first_diff:
            return -1 if first_diff < 0 else 1
    return 0


_DPKG = re.compile(r"^(?:(\d+):)?([0-9][A-Za-z0-9.+~:-]*?)(?:-([A-Za-z0-9.+~]+))?$")


@total_ordering
class _OsVersion:
    """OS パッケージのバージョン。規則ごとに _cmp (負・0・正) を実装する。"""

    def _cmp(self, other: Any) -> int:
        raise NotImplementedError

    def _key(self) -> tuple[Any, ...]:
        raise NotImplementedError

    def __eq__(self, other: object) -> bool:
        return self._cmp(other) == 0 if type(other) is type(self) else NotImplemented

    def __lt__(self, other: object) -> bool:
        return self._cmp(other) < 0 if type(other) is type(self) else NotImplemented

    def __hash__(self) -> int:
        return hash(self._key())


class DebianVersion(_OsVersion):
    """Debian のバージョン ([epoch:]upstream_version[-debian_revision])。"""

    def __init__(self, value: str) -> None:
        m = _DPKG.match(value)
        if m is None:
            raise ValueError(value)
        self.epoch = int(m.group(1) or 0)
        self.upstream = m.group(2)
        self.revision = m.group(3) or ""

    def _cmp(self, other: DebianVersion) -> int:
        if self.epoch != other.epoch:
            return -1 if self.epoch < other.epoch else 1
        return _dpkg_part_cmp(self.upstream, other.upstream) or _dpkg_part_cmp(self.revision, other.revision)

    def _key(self) -> tuple[Any, ...]:
        return (self.epoch, self.upstream, self.revision)


_APK = re.compile(
    r"^(\d+(?:\.\d+)*)([a-z])?((?:_(?:alpha|beta|pre|rc|cvs|svn|git|hg|p)\d*)*)(?:~[0-9a-f]+)?(?:-r(\d+))?$"
)
_APK_SUFFIX = {"alpha": -4, "beta": -3, "pre": -2, "rc": -1, "cvs": 1, "svn": 2, "git": 3, "hg": 4, "p": 5}


def _cmp(a: Any, b: Any) -> int:
    return (a > b) - (a < b)


class ApkVersion(_OsVersion):
    """apk のバージョン (数字[.数字...][英字][_接尾辞[数字]...][-r改訂])。"""

    def __init__(self, value: str) -> None:
        m = _APK.match(value)
        if m is None:
            raise ValueError(value)
        self.numbers = m.group(1).split(".")
        self.letter = m.group(2) or ""
        # 接尾辞の終わりは 0。_rc1 などはそれより前、_p1 などは後になる
        self.suffixes = tuple(
            (_APK_SUFFIX[s.rstrip("0123456789")], int(s[len(s.rstrip("0123456789")):] or 0))
            for s in m.group(3).split("_")[1:]
        ) + ((0, 0),)
        self.revision = int(m.group(4) or 0)

    def _cmp(self, other: ApkVersion) -> int:
        for i, (x, y) in enumerate(zip(self.numbers, other.numbers, strict=False)):
            # 2 つ目以降で 0 から始まる数字は、小数のように文字として比べる (1.05 < 1.1)
            fraction = i > 0 and (x[0] == "0" or y[0] == "0")
            if c := _cmp(x, y) if fraction else _cmp(int(x), int(y)):
                return c
        return (_cmp(len(self.numbers), len(other.numbers)) or _cmp(self.letter, other.letter)
                or _cmp(self.suffixes, other.suffixes) or _cmp(self.revision, other.revision))

    def _key(self) -> tuple[Any, ...]:
        return (tuple(self.numbers), self.letter, self.suffixes, self.revision)


_RPM_TOKEN = re.compile(r"~|\^|\d+|[A-Za-z]+")


def _rpm_part_cmp(a: str, b: str) -> int:
    """version / release どうしの比較 (rpm の rpmvercmp)。"~" は終端より前、"^" は終端より後。"""
    xs, ys = _RPM_TOKEN.findall(a), _RPM_TOKEN.findall(b)
    for i in range(max(len(xs), len(ys))):
        x, y = (xs[i] if i < len(xs) else None), (ys[i] if i < len(ys) else None)
        if x == y:
            continue
        if "~" in (x, y):
            return -1 if x == "~" else 1
        if "^" in (x, y):
            # 終端とだけ比べて後。ほかの文字とでは前
            return (1 if y is None else -1) if x == "^" else (-1 if x is None else 1)
        if x is None or y is None:
            return -1 if x is None else 1
        if x.isdigit() != y.isdigit():
            return 1 if x.isdigit() else -1
        if c := _cmp(int(x), int(y)) if x.isdigit() else _cmp(x, y):
            return c
    return 0


_RPM = re.compile(r"^(?:(\d+):)?([^-:\s]+)(?:-([^-:\s]+))?$")


class RpmVersion(_OsVersion):
    """rpm のバージョン ([epoch:]version[-release])。"""

    def __init__(self, value: str) -> None:
        m = _RPM.match(value)
        if m is None:
            raise ValueError(value)
        self.epoch = int(m.group(1) or 0)
        self.version = m.group(2)
        self.release = m.group(3) or ""

    def same_stream(self, other: RpmVersion) -> bool:
        """同じ系列の版か。

        Red Hat のモジュール (nodejs:24 と nodejs:26 など) は系列ごとに更新が出るが、OSV には系列が
        書かれていない。release の目印と、version の最初の数字で見分ける。モジュールでないものは 1 系列。
        """
        modular, other_modular = ".module+" in self.release, ".module+" in other.release
        if modular != other_modular:
            return False
        return not modular or self.version.split(".")[0] == other.version.split(".")[0]

    def _cmp(self, other: RpmVersion) -> int:
        return (_cmp(self.epoch, other.epoch) or _rpm_part_cmp(self.version, other.version)
                or _rpm_part_cmp(self.release, other.release))

    def _key(self) -> tuple[Any, ...]:
        return (self.epoch, tuple(_RPM_TOKEN.findall(self.version)), tuple(_RPM_TOKEN.findall(self.release)))


def _semver_key(value: str) -> tuple[Any, ...]:
    m = _SEMVER.match(value)
    if m is None:
        raise ValueError(value)
    major, minor, patch, pre = m.groups()
    # プレリリースは正式版より前。識別子は数字 < 英数字、数字どうしは数値で比べる
    pre_key: tuple[Any, ...] = (1,) if pre is None else (0, *(
        (0, int(p), "") if p.isdigit() else (1, 0, p) for p in pre.split(".")
    ))
    return (int(major), int(minor), int(patch), pre_key)


def version_key(ecosystem: str, value: str) -> Any:
    """比較用のキー。解釈できなければ ValueError。"""
    if value == "0":
        return MIN
    if ecosystem == "PyPI":
        try:
            return Version(value)
        except InvalidVersion as e:
            raise ValueError(value) from e
    if _is_semver(ecosystem):
        return _semver_key(value)
    if ecosystem.startswith(DPKG_PREFIXES):
        return DebianVersion(value)
    if ecosystem.startswith(APK_PREFIXES):
        return ApkVersion(value)
    if ecosystem.startswith(REDHAT_PREFIX):
        return RpmVersion(value)
    raise ValueError(f"unsupported ecosystem: {ecosystem}")


def _event_value(event: dict[str, Any]) -> tuple[str, str] | None:
    for kind in ("introduced", "fixed", "last_affected"):
        if isinstance(event.get(kind), str):
            return kind, event[kind]
    return None  # limit 等は使わない


def in_range(ecosystem: str, version: str, rng: dict[str, Any]) -> bool | None:
    """1 つの range に入るか。評価できない range なら None。"""
    if rng.get("type") not in EVALUABLE_RANGE_TYPES:
        return None
    try:
        v = version_key(ecosystem, version)
        events = []
        for ev in rng.get("events") or []:
            kv = _event_value(ev) if isinstance(ev, dict) else None
            if kv is not None:
                events.append((version_key(ecosystem, kv[1]), kv[0]))
    except ValueError:
        return None
    if any(kind == "fixed" and key is MIN for key, kind in events):
        return False  # fixed: "0" は「この配布元のパッケージは影響を受けたことが無い」(Alpine の書き方)
    if isinstance(v, RpmVersion) and not all(v.same_stream(k) for k, kind in events if kind == "fixed"):
        return False
    affected = False
    for key, kind in sorted(events, key=lambda e: e[0]):
        if kind == "introduced" and v >= key:
            affected = True
        elif kind == "fixed" and v >= key or kind == "last_affected" and v > key:
            affected = False
    return affected


def is_affected(
    ecosystem: str, version: str, ranges: list[dict[str, Any]], versions: list[str]
) -> bool | None:
    """影響を受けるなら True、受けないなら False、どれも評価できなければ None。"""
    if versions:
        try:
            key = version_key(ecosystem, version)
            if any(version_key(ecosystem, x) == key for x in versions if x != "0"):
                return True
        except ValueError:
            if version in versions:
                return True
    results = [in_range(ecosystem, version, r) for r in ranges]
    if any(r is True for r in results):
        return True
    if versions or any(r is False for r in results):
        return False
    return None


def smallest_fix_above(ecosystem: str, version: str, fixed: list[str]) -> str | None:
    """今のバージョンより新しい修正版のうち最小のもの。"""
    try:
        current = version_key(ecosystem, version)
    except ValueError:
        return None
    candidates = []
    for f in fixed:
        try:
            key = version_key(ecosystem, f)
        except ValueError:
            continue
        if key > current:
            candidates.append((key, f))
    return min(candidates)[1] if candidates else None
