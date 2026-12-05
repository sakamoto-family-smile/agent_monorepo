"""トークのコマンドと「次へ」の postback の解釈 (PROPOSAL-0021 §4.5)。

    検索 <語>        名前・ふりがな・住所・メモの部分一致
    一覧 [間柄|側]   ふりがな順。10 件ずつ
    登録             フォーム (LIFF) を開くボタン
    重複             今の名簿の重複の疑い
    書き出し [上書き] スプレッドシートへ書き出す
    取り込み         スプレッドシートを読み、確認画面のリンクを返す
    使い方
"""
from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import parse_qs, urlencode

from app.domain import RELATIONS, SIDES, nfkc

# よく使う言い方 → 間柄の選択肢
RELATION_ALIASES: dict[str, str] = {
    "兄弟": "兄弟姉妹",
    "姉妹": "兄弟姉妹",
    "兄": "兄弟姉妹",
    "弟": "兄弟姉妹",
    "姉": "兄弟姉妹",
    "妹": "兄弟姉妹",
    "祖父": "祖父母",
    "祖母": "祖父母",
    "友人": "友人・知人",
    "知人": "友人・知人",
    "友達": "友人・知人",
    "仕事": "仕事関係",
    "親族": "親戚",
}
SIDE_ALIASES: dict[str, str] = {"夫": "夫側", "妻": "妻側"}

# postback の data (300 文字まで) に「次へ」の検索語を入れるため。日本語 1 文字は URL エンコードで 9 文字
MAX_QUERY_CHARS = 25


@dataclass(frozen=True)
class Search:
    query: str
    offset: int = 0


@dataclass(frozen=True)
class ListEntries:
    relation: str | None = None
    side: str | None = None
    offset: int = 0


@dataclass(frozen=True)
class Help:
    pass


@dataclass(frozen=True)
class Export:
    # 取り込んでいないシートの変更を捨てて書き出す (`書き出し 上書き`)
    force: bool = False


@dataclass(frozen=True)
class Import:
    pass


@dataclass(frozen=True)
class Register:
    pass


@dataclass(frozen=True)
class Duplicates:
    pass


@dataclass(frozen=True)
class Invalid:
    """コマンドの形は分かったが、引数が正しくない。message をそのまま返す。"""

    message: str


@dataclass(frozen=True)
class Unknown:
    pass


Command = Search | ListEntries | Help | Export | Import | Register | Duplicates | Invalid | Unknown

_HELP_WORDS = {"使い方", "つかいかた", "ヘルプ", "help", "?"}


def _split(text: str) -> tuple[str, str]:
    t = nfkc(text)
    for word in ("検索", "一覧", "書き出し"):
        if t.startswith(word):
            return word, t[len(word):].strip()
    return t, ""


def parse_list_filter(arg: str, offset: int = 0) -> ListEntries | Invalid:
    if not arg:
        return ListEntries(offset=offset)
    rel = RELATION_ALIASES.get(arg, arg)
    if rel in RELATIONS:
        return ListEntries(relation=rel, offset=offset)
    side = SIDE_ALIASES.get(arg, arg)
    if side in SIDES:
        return ListEntries(side=side, offset=offset)
    return Invalid("「一覧」のあとには、次のどれかを付けてください。\n" + " / ".join(RELATIONS + SIDES))


def parse_text(text: str) -> Command:
    word, arg = _split(text)
    if word == "検索":
        if not arg:
            return Invalid("「検索 山田」のように、探す言葉を付けて送ってください。")
        return Search(query=arg[:MAX_QUERY_CHARS])
    if word == "一覧":
        return parse_list_filter(arg)
    if word == "書き出し":
        if not arg:
            return Export()
        if arg == "上書き":
            return Export(force=True)
        return Invalid("「書き出し」か「書き出し 上書き」と送ってください。")
    if word in {"取り込み", "取込", "取り込む", "読み込み"}:
        return Import()
    if word in {"登録", "追加", "新規"}:
        return Register()
    if word in {"重複", "重複チェック"}:
        return Duplicates()
    if word.lower() in _HELP_WORDS:
        return Help()
    return Unknown()


def search_postback(query: str, offset: int) -> str:
    return urlencode({"a": "search", "q": query, "o": offset})


def list_postback(cmd: ListEntries, offset: int) -> str:
    params: dict[str, str | int] = {"a": "list", "o": offset}
    if cmd.relation:
        params["r"] = cmd.relation
    if cmd.side:
        params["s"] = cmd.side
    return urlencode(params)


def _offset(params: dict[str, list[str]]) -> int | None:
    raw = (params.get("o") or ["0"])[0]
    return int(raw) if raw.isdigit() else None


def parse_postback(data: str) -> Command:
    params = parse_qs(data)
    action = (params.get("a") or [""])[0]
    offset = _offset(params)
    if offset is None:
        return Unknown()
    if action == "search":
        query = (params.get("q") or [""])[0]
        return Search(query=query[:MAX_QUERY_CHARS], offset=offset) if query else Unknown()
    if action == "list":
        relation = (params.get("r") or [""])[0]
        side = (params.get("s") or [""])[0]
        if relation and relation not in RELATIONS or side and side not in SIDES:
            return Unknown()
        return ListEntries(relation=relation or None, side=side or None, offset=offset)
    return Unknown()
