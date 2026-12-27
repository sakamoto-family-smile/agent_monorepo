"""1 回分の入力。値を確かめて設定ファイルに書き、結果の文だけを返す。"""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass, field
from pathlib import Path

from .envfile import read_values, write_values
from .forms import MEMBER_LABEL_HINT, MEMBER_LABEL_PATTERN, Field, Form, merge_member
from .line_api import CheckError

MEMBER_LABEL_INPUT = "member_label"


@dataclass(frozen=True)
class Result:
    messages: dict[str, str] = field(default_factory=dict)  # 保存できた項目
    errors: dict[str, str] = field(default_factory=dict)  # 保存しなかった項目


class FormSession:
    def __init__(self, form: Form, fields: tuple[Field, ...], env_path: Path) -> None:
        self.form = form
        self.fields = fields
        self._env_path = env_path
        self._saved: frozenset[str] = frozenset()
        self._lock = threading.Lock()

    def filled(self) -> dict[str, bool]:
        values = read_values(self._env_path)
        return {f.name: bool(values.get(f.name)) for f in self.fields}

    @property
    def saved(self) -> frozenset[str]:
        return self._saved

    def is_complete(self) -> bool:
        """この回で何か保存し、出している項目がすべて埋まった。"""
        return bool(self._saved) and all(self.filled().values())

    def submit(self, data: dict[str, str]) -> Result:
        """空欄は今の設定のまま。正しい項目だけ保存し、違う項目は理由を返す。"""
        with self._lock:
            messages: dict[str, str] = {}
            errors: dict[str, str] = {}
            updates: dict[str, str] = {}
            for f in self.fields:
                value = data.get(f.name, "").strip()
                label = data.get(MEMBER_LABEL_INPUT, "").strip() if f.has_member_label else ""
                if not value:
                    if label:
                        errors[f.name] = "表示名と一緒に、ユーザーID も入れてください"
                    continue
                try:
                    updates[f.name], messages[f.name] = self._accept(f, value, label)
                except CheckError as e:
                    errors[f.name] = str(e)
            if updates:
                write_values(self._env_path, updates)
                self._saved = self._saved | frozenset(updates)
            return Result(messages, errors)

    def _accept(self, f: Field, value: str, label: str) -> tuple[str, str]:
        """(書き込む値, 画面に出す文)"""
        if not re.fullmatch(f.pattern, value):
            raise CheckError(f.hint)
        if label and not MEMBER_LABEL_PATTERN.fullmatch(label):
            raise CheckError(MEMBER_LABEL_HINT)
        message = f.check(value) if f.check else "保存しました"
        if f.is_member_list:
            current = read_values(self._env_path).get(f.name, "")
            return merge_member(current, value, label), message
        return value, message
