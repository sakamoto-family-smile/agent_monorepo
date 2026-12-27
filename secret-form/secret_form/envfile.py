"""設定ファイル (KEY=VALUE) の読み書き。値を画面やログに出さない。"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path


def read_values(path: Path) -> dict[str, str]:
    values = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        name, sep, value = line.strip().partition("=")
        if sep and not name.startswith("#"):
            values[name.strip()] = value.strip()
    return values


def create_from_example(path: Path) -> None:
    """設定ファイルがまだ無ければ、隣の .example から 0600 で作る。"""
    example = path.with_name(f"{path.name}.example")
    if path.exists() or path.is_symlink() or not example.is_file():
        return
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
        f.write(example.read_text(encoding="utf-8"))


def write_values(path: Path, updates: dict[str, str]) -> None:
    """updates の行だけを置き換える (無ければ末尾に足す)。途中で落ちても元のファイルが残る。"""
    if any("\n" in v or "\r" in v for v in updates.values()):
        raise ValueError("値に改行は使えません")
    lines = path.read_text(encoding="utf-8").splitlines()
    names = [line.strip().partition("=")[0].strip() for line in lines]
    replaced = [
        f"{name}={updates[name]}" if name in updates else line
        for name, line in zip(names, lines)
    ]
    added = [f"{name}={value}" for name, value in updates.items() if name not in names]

    # mkstemp は 0600 で作る
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write("\n".join(replaced + added) + "\n")
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
