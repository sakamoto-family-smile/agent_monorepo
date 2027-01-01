"""本番イメージの SBOM (syft の CycloneDX JSON) から照合用のコンポーネント一覧を作る。

SBOM は running.py (動いているコンテナ) と images.py (Cloud Run) がホストで作って data/sbom/images/ に置く。
ここはファイルを読むだけで、ネットワークには出ない。

- OS パッケージ (pkg:deb/debian): Debian の Advisory はソースパッケージ単位なので、
  purl の ``upstream`` (ソース名[@ソースのバージョン]) で引き当てる。エコシステムは ``Debian:<メジャー版>``
  Ubuntu も同じ (``Ubuntu:<版>``。偶数年の 4 月の版は ``:LTS`` が付く)
- OS パッケージ (pkg:apk): Advisory は元のパッケージ (origin) 単位。``upstream`` で引き当てる
- OS パッケージ (pkg:rpm/redhat): Advisory はバイナリパッケージ単位。epoch は purl の修飾子にある
- 実行環境・DB (pkg:generic/python・node・postgresql・redis): 公式イメージが /usr/local に入れる本体。Bitnami の
  Advisory (上流のバージョン番号で範囲を持つ) で照合する。NodeSource・PGDG の apt で入れたものも同じ扱い
- ライブラリ (pkg:pypi・pkg:npm): lockfile と同じ表記にそろえる。lockfile に無いもの
  (ベースイメージの pip など) もここで拾える
- 実行ファイルに埋め込まれたもの (pkg:golang・pkg:cargo): Go は本体 (stdlib) も含む
それ以外 は ``purl:<type>`` のエコシステムで残し、未対応として数える。
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote

from .lockfiles import (
    Component,
    ParsedLockfile,
    _npm_purl,
    _pypi_purl,
    canonical_pypi_name,
)

# syft が見つけた実行環境の本体 → Bitnami の Advisory でのパッケージ名
RUNTIMES = {"python": "python", "node": "node", "postgresql": "postgresql", "redis": "redis"}
# Debian 以外の apt リポジトリから入れた実行環境 ((パッケージ名, バージョンの目印) → Bitnami の名前)。
# Debian のセキュリティトラッカーとは版が違うので、上流のバージョンで実行環境として照合する
THIRD_PARTY_DEBS = ((re.compile(r"^nodejs$"), "nodesource", "node"),
                    (re.compile(r"^postgresql-\d+$"), ".pgdg", "postgresql"))
_DEBIAN_DISTRO = re.compile(r"^debian-(\d+)")
_UBUNTU_DISTRO = re.compile(r"^ubuntu-(\d+)\.(\d+)")
_ALPINE_DISTRO = re.compile(r"^alpine-(\d+\.\d+)")
_RHEL_DISTRO = re.compile(r"^rhel-(\d+)")


class InvalidSbom(ValueError):
    pass


def parse_purl(purl: str) -> tuple[str, str, str, str, dict[str, str]]:
    """purl を (type, namespace, name, version, qualifiers) に分ける (各部分は % を戻す)。"""
    if not purl.startswith("pkg:"):
        raise ValueError(purl)
    rest = purl[4:].split("#", 1)[0]
    rest, _, query = rest.partition("?")
    path, _, version = rest.rpartition("@") if "@" in rest else (rest, "", "")
    type_, _, path = path.partition("/")
    namespace, _, name = path.rpartition("/")
    qualifiers = {}
    for pair in query.split("&") if query else []:
        k, _, v = pair.partition("=")
        qualifiers[k.lower()] = unquote(v)
    return type_.lower(), unquote(namespace), unquote(name), unquote(version), qualifiers


def _runtime(name: str, version: str) -> Component:
    # Bitnami は 3 桁で書く。PostgreSQL の版は 2 桁 (17.6) なので、比べられるように補う
    padded = f"{version}.0" if re.fullmatch(r"\d+\.\d+", version) else version
    return Component("Bitnami", RUNTIMES[name], padded, f"pkg:generic/{name}@{version}", False, "runtime")


def _debian(name: str, version: str, q: dict[str, str], os_major: str | None) -> Component | None:
    for pattern, marker, runtime in THIRD_PARTY_DEBS:
        if pattern.match(name) and marker in version:
            return _runtime(runtime, version.split(":", 1)[-1].split("-", 1)[0])
    m = _DEBIAN_DISTRO.match(q.get("distro", ""))
    major = m.group(1) if m else os_major
    if major is None:
        return None
    src, _, src_version = q.get("upstream", "").partition("@")
    src, version = (src or name), (src_version or version)
    purl = f"pkg:deb/debian/{quote(src, safe='')}@{quote(version, safe='')}?distro=debian-{major}"
    return Component(f"Debian:{major}", src, version, purl, False, "runtime")


def _ubuntu(name: str, version: str, q: dict[str, str]) -> Component | None:
    m = _UBUNTU_DISTRO.match(q.get("distro", ""))
    if m is None:
        return None
    year, month = m.groups()
    lts = ":LTS" if int(year) % 2 == 0 and month == "04" else ""
    src, _, src_version = q.get("upstream", "").partition("@")
    src, version = (src or name), (src_version or version)
    purl = f"pkg:deb/ubuntu/{quote(src, safe='')}@{quote(version, safe='')}?distro=ubuntu-{year}.{month}"
    return Component(f"Ubuntu:{year}.{month}{lts}", src, version, purl, False, "runtime")


def _apk(namespace: str, name: str, version: str, q: dict[str, str]) -> Component | None:
    m = _ALPINE_DISTRO.match(q.get("distro", ""))
    if namespace == "alpine" and m is not None:
        ecosystem, distro = f"Alpine:v{m.group(1)}", f"?distro=alpine-{m.group(1)}"
    elif namespace in ("wolfi", "chainguard"):
        ecosystem, distro = namespace.title(), ""
    else:
        return None
    src = q.get("upstream") or name
    return Component(ecosystem, src, version, f"pkg:apk/{namespace}/{quote(src, safe='')}@{version}{distro}",
                     False, "runtime")


def _redhat(name: str, version: str, q: dict[str, str]) -> Component | None:
    m = _RHEL_DISTRO.match(q.get("distro", ""))
    if m is None:
        return None
    epoch = q.get("epoch") or "0"
    full = version if epoch == "0" else f"{epoch}:{version}"
    return Component(f"Red Hat:{m.group(1)}", name, full,
                     f"pkg:rpm/redhat/{name}@{quote(full, safe='')}?distro=rhel-{m.group(1)}", False, "runtime")


def _os_package(type_: str, namespace: str, name: str, version: str, q: dict[str, str],
                os_major: str | None) -> Component | None:
    if (type_, namespace) == ("deb", "debian"):
        return _debian(name, version, q, os_major)
    if (type_, namespace) == ("deb", "ubuntu"):
        return _ubuntu(name, version, q)
    if type_ == "apk":
        return _apk(namespace, name, version, q)
    if (type_, namespace) == ("rpm", "redhat"):
        return _redhat(name, version, q)
    return None


def _component(purl: str, os_major: str | None) -> Component | None:
    try:
        type_, namespace, name, version, q = parse_purl(purl)
    except ValueError:
        return None
    if not name or not version:
        return None
    if (os_package := _os_package(type_, namespace, name, version, q, os_major)) is not None:
        return os_package
    if type_ == "pypi":
        return Component("PyPI", canonical_pypi_name(name), version, _pypi_purl(name, version), False, "runtime")
    if type_ == "npm":
        full = f"{namespace}/{name}" if namespace else name
        return Component("npm", full, version, _npm_purl(full, version), False, "runtime")
    if type_ == "golang":
        full = f"{namespace}/{name}" if namespace else name
        return Component("Go", full, version, f"pkg:golang/{full}@{version}", False, "runtime")
    if type_ == "cargo":
        return Component("crates.io", name, version, f"pkg:cargo/{name}@{version}", False, "runtime")
    if type_ == "generic" and name in RUNTIMES:
        return _runtime(name, version)
    return Component(f"purl:{type_}", f"{namespace}/{name}" if namespace else name, version,
                     purl.split("?", 1)[0], False, "runtime")


def _os_major(components: list[dict[str, Any]]) -> str | None:
    for c in components:
        if c.get("type") == "operating-system" and c.get("name") == "debian":
            m = re.match(r"^(\d+)", str(c.get("version") or ""))
            if m:
                return m.group(1)
    return None


def parse_image_sbom(path: Path, display_path: str, digest: str) -> ParsedLockfile:
    """``digest`` (sha256:...) はイメージのダイジェスト。SBOM の識別に使う。"""
    try:
        data = json.loads(path.read_bytes())
    except (OSError, json.JSONDecodeError) as e:
        raise InvalidSbom(f"{path.name}: {e}") from e
    if not isinstance(data, dict) or data.get("bomFormat") != "CycloneDX":
        raise InvalidSbom(f"{path.name}: CycloneDX の JSON ではありません")
    raw = [c for c in data.get("components") or [] if isinstance(c, dict)]
    os_major = _os_major(raw)
    seen: dict[str, Component] = {}
    for c in raw:
        purl = c.get("purl")
        if isinstance(purl, str) and (comp := _component(purl, os_major)) is not None:
            seen.setdefault(comp.purl, comp)
    return ParsedLockfile(
        display_path, digest.removeprefix("sha256:"), tuple(sorted(seen.values(), key=lambda c: c.purl)),
        kind="image", subject=digest,
    )
