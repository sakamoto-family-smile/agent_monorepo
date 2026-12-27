"""入力ページの種類。書き込めるファイルと項目は、ここに登録したものだけ。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from .line_api import check_access_token

REPO_ROOT = Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class Field:
    name: str  # 設定ファイルの変数名
    label: str
    where: str  # どこからコピーするか
    pattern: str  # env ファイルで意味を持つ文字 ($ や引用符など) を通さない形にする
    hint: str  # 形が違うときに出す文
    check: Optional[Callable[[str], str]] = None  # 保存前の確認。結果の文を返す
    # True なら「値:表示名」をカンマ区切りで持つ項目で、置き換えずに 1 人ずつ足す
    is_member_list: bool = False


@dataclass(frozen=True)
class Form:
    title: str
    env_file: str  # リポジトリの直下からのパス
    fields: tuple[Field, ...]
    link_label: str
    link_url: str


FORMS: dict[str, Form] = {
    "household": Form(
        title="家計ボットの設定",
        env_file="lifeplanner-agent/config/local.env",
        fields=(
            Field(
                name="LINE_CHANNEL_SECRET",
                label="チャネルシークレット",
                where="「チャネル基本設定」",
                pattern=r"[0-9a-f]{32}",
                hint="チャネルシークレットは、数字と a〜f の 32 文字です",
            ),
            Field(
                name="LINE_CHANNEL_ACCESS_TOKEN",
                label="チャネルアクセストークン（長期）",
                where="「Messaging API設定」のいちばん下",
                pattern=r"[A-Za-z0-9+/=._-]{100,400}",
                hint="アクセストークンの形ではありません (170 文字ほどの英数字です)",
                check=check_access_token,
            ),
            Field(
                name="ALLOWED_LINE_USER_IDS",
                label="あなたのユーザーID",
                where="「チャネル基本設定」のいちばん下",
                pattern=r"U[0-9a-f]{32}",
                hint="ユーザーID は U で始まる 33 文字です (@ で始まる LINE ID とは別です)",
                is_member_list=True,
            ),
        ),
        link_label="LINE Developers を開く",
        link_url="https://developers.line.biz/console/",
    ),
}

MEMBER_LABEL_PATTERN = re.compile(r"[^\s,:#=\"'`$\\\x00-\x1f\x7f]{1,20}")
MEMBER_LABEL_HINT = "表示名は 20 文字までで、空白や記号 ( , : # = $ など) は使えません"


def select_fields(form: Form, only: Optional[list[str]]) -> tuple[Field, ...]:
    """only の項目だけに絞る (トークンの更新など)。"""
    if not only:
        return form.fields
    unknown = set(only) - {f.name for f in form.fields}
    if unknown:
        raise ValueError(f"登録されていない項目です: {', '.join(sorted(unknown))}")
    return tuple(f for f in form.fields if f.name in only)


def merge_member(current: str, user_id: str, label: str) -> str:
    """`<ID>:表示名,...` に 1 人足す。同じ ID がいれば表示名だけ替える。"""
    items = [item.strip() for item in current.split(",") if item.strip()]
    entry = f"{user_id}:{label}" if label else user_id
    ids = [item.partition(":")[0].strip() for item in items]
    if user_id not in ids:
        return ",".join([*items, entry])
    if not label:
        return ",".join(items)
    return ",".join(entry if i == user_id else item for i, item in zip(ids, items))
