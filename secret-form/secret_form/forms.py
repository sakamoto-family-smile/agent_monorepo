"""入力ページの種類。書き込めるファイルと項目は、ここに登録したものだけ。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from .line_api import check_access_token

REPO_ROOT = Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class Link:
    label: str
    url: str


@dataclass(frozen=True)
class Field:
    name: str  # 設定ファイルの変数名
    label: str
    where: str  # どこからコピーするか
    pattern: str  # env ファイルで意味を持つ文字 ($ や引用符など) を通さない形にする
    hint: str  # 形が違うときに出す文
    link: Link  # コピー元の画面
    check: Optional[Callable[[str], str]] = None  # 保存前の確認。結果の文を返す
    # True ならカンマ区切りで持つ項目で、置き換えずに 1 人ずつ足す
    is_member_list: bool = False
    # True なら is_member_list の 1 人分を「値:表示名」で持つ (表示名を読めるエージェントだけ)
    has_member_label: bool = False


@dataclass(frozen=True)
class Form:
    title: str
    env_file: str  # リポジトリの直下からのパス。無ければ <env_file>.example から作る
    fields: tuple[Field, ...]


LINE_CONSOLE = Link("LINE Developers を開く", "https://developers.line.biz/console/")
GITHUB_TOKENS = Link("GitHub のトークン画面を開く", "https://github.com/settings/personal-access-tokens")
CLAUDE_TOKEN_DOCS = Link("トークンの作り方を開く", "https://code.claude.com/docs/en/authentication")
BRAVE_KEYS = Link("Brave Search API を開く", "https://api-dashboard.search.brave.com/app/keys")
EDINET_KEYS = Link("EDINET API を開く", "https://api.edinet-fsa.go.jp/api/auth/index.aspx?mode=1")


def _line_secret(name: str = "LINE_CHANNEL_SECRET") -> Field:
    return Field(
        name=name,
        label="チャネルシークレット",
        where="「チャネル基本設定」",
        pattern=r"[0-9a-f]{32}",
        hint="チャネルシークレットは、数字と a〜f の 32 文字です",
        link=LINE_CONSOLE,
    )


def _line_token(name: str = "LINE_CHANNEL_ACCESS_TOKEN") -> Field:
    return Field(
        name=name,
        label="チャネルアクセストークン（長期）",
        where="「Messaging API設定」のいちばん下",
        pattern=r"[A-Za-z0-9+/=._-]{100,400}",
        hint="アクセストークンの形ではありません (170 文字ほどの英数字です)",
        link=LINE_CONSOLE,
        check=check_access_token,
    )


def _line_user(name: str, label: str = "あなたのユーザーID", has_member_label: bool = False) -> Field:
    return Field(
        name=name,
        label=label,
        where="「チャネル基本設定」のいちばん下",
        pattern=r"U[0-9a-f]{32}",
        hint="ユーザーID は U で始まる 33 文字です (@ で始まる LINE ID とは別です)",
        link=LINE_CONSOLE,
        is_member_list=True,
        has_member_label=has_member_label,
    )


def _github_token(name: str, where: str) -> Field:
    return Field(
        name=name,
        label="GitHub のトークン",
        where=where,
        pattern=r"github_pat_[A-Za-z0-9_]{20,200}",
        hint="トークンは github_pat_ で始まります (fine-grained のもの)",
        link=GITHUB_TOKENS,
    )


# LLM gateway のキーや DB のパスワードは make が自動で書くので、ここには入れない
FORMS: dict[str, Form] = {
    "household": Form(
        title="家計ボットの設定",
        env_file="lifeplanner-agent/config/local.env",
        fields=(
            _line_secret(),
            _line_token(),
            _line_user("ALLOWED_LINE_USER_IDS", has_member_label=True),
            Field(
                name="CLAUDE_CODE_OAUTH_TOKEN",
                label="Claude の定額プランのトークン",
                where="Mac のターミナルで claude setup-token を実行した結果",
                pattern=r"sk-ant-oat01-[A-Za-z0-9_-]{60,200}",
                hint="トークンは sk-ant-oat01- で始まります (改行が入っていないか確かめてください)",
                link=CLAUDE_TOKEN_DOCS,
            ),
        ),
    ),
    "stock": Form(
        title="株ボットの設定",
        env_file="stock-analysis-agent/config/local.env",
        fields=(
            _line_secret(),
            _line_token(),
            _line_user("FAMILY_USER_IDS", label="使ってよい人のユーザーID"),
            Field(
                name="BRAVE_API_KEY",
                label="Brave Search の API キー",
                where="「API Keys」",
                pattern=r"[A-Za-z0-9_-]{20,64}",
                hint="API キーの形ではありません (30 文字ほどの英数字です)",
                link=BRAVE_KEYS,
            ),
            Field(
                name="EDINET_API_KEY",
                label="EDINET の API キー",
                where="ログイン後の API キーの画面",
                pattern=r"[0-9a-f]{32}",
                hint="API キーは、数字と a〜f の 32 文字です",
                link=EDINET_KEYS,
            ),
        ),
    ),
    "fujisawa": Form(
        title="藤沢ボットの設定",
        env_file="fujisawa-info-bot/config/local.env",
        fields=(
            _line_secret("FUJISAWA_INFO_BOT_LINE_CHANNEL_SECRET"),
            _line_token("FUJISAWA_INFO_BOT_LINE_CHANNEL_ACCESS_TOKEN"),
        ),
    ),
    "golf-notes": Form(
        title="ゴルフノートの設定",
        env_file="golf-notes-agent/config/local.env",
        fields=(_line_secret(), _line_token(), _line_user("ALLOWED_USER_IDS")),
    ),
    "couple-roster": Form(
        title="名簿ボットの設定",
        env_file="couple-roster-bot/config/local.env",
        fields=(_line_secret(), _line_token(), _line_user("ALLOWED_LINE_USER_IDS", has_member_label=True)),
    ),
    "security-notify": Form(
        title="セキュリティ通知の設定",
        env_file="security-platform/config/notify.env",
        fields=(
            _line_token(),
            _line_user("LINE_USER_IDS", label="通知を受け取る人のユーザーID"),
            _github_token("GITHUB_ISSUES_TOKEN", "対象リポジトリだけ、Issues: Read and write"),
        ),
    ),
    "security-remediation": Form(
        title="自動改修の設定",
        env_file="security-platform/config/remediation.env",
        fields=(
            _github_token(
                "REMEDIATION_GITHUB_TOKEN",
                "対象リポジトリだけ、Contents と Pull requests: Read and write、"
                "Actions と Commit statuses: Read (Workflows は付けない)",
            ),
        ),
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
