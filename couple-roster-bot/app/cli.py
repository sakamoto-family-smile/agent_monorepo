"""コンテナの中で使う管理コマンド。

    python -m app.cli migrate
    python -m app.cli add --name 山田太郎 --address 東京都… --relation 親戚 [--kana やまだたろう] [--postal 123-4567] ...
    python -m app.cli search 山田
    python -m app.cli export [--force]   # スプレッドシートへ書き出す (LINE の「書き出し」と同じ)
    python -m app.cli backup             # 今日のバックアップを今すぐ作り、削除から 30 日過ぎた人を消す

PR1 では登録のフォームが無いので、動作確認用のデータは add で入れる。
"""
from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy.engine import Engine

from app.config import Settings
from app.db import engine as db
from app.deps import utcnow
from app.domain import RELATIONS, SIDES, EntryInput, ValidationError
from app.repositories import entries as repo

CLI_USER = "cli"


def _cmd_migrate(settings: Settings, _args: argparse.Namespace) -> int:
    db.upgrade(settings.database_url)
    print(f"migrated: {db.redact(settings.database_url)}")
    return 0


def _cmd_add(settings: Settings, args: argparse.Namespace) -> int:
    try:
        inp = EntryInput.validate(
            name=args.name,
            address1=args.address,
            relation=args.relation,
            kana=args.kana,
            postal_code=args.postal,
            address2=args.address2,
            side=args.side,
            note=args.note,
        )
    except ValidationError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    engine = db.make_engine(settings.database_url)
    try:
        with engine.begin() as conn:
            entry = repo.create(conn, inp, CLI_USER, utcnow())
    finally:
        engine.dispose()
    print(f"added: id={entry.id}")
    return 0


def _cmd_search(settings: Settings, args: argparse.Namespace) -> int:
    engine = db.make_engine(settings.database_url)
    try:
        with engine.connect() as conn:
            page = repo.search(conn, args.query, limit=args.limit)
    finally:
        engine.dispose()
    for e in page.items:
        print(f"{e.id}\t{e.relation}\t{e.name}\t{e.kana or ''}\t{e.postal_code or ''}\t{e.address1}")
    print(f"-- {page.total} 件")
    return 0


def _cmd_export(settings: Settings, args: argparse.Namespace) -> int:
    from app.handlers import export_messages
    from app.sheets.client import build_client
    from app.sheets.export import Status, run_export

    engine = db.make_engine(settings.database_url)
    try:
        result = run_export(engine, build_client(settings), settings, by=CLI_USER, clock=utcnow, force=args.force)
    finally:
        engine.dispose()
    for message in export_messages(result):
        print(message["text"])
    return 0 if result.status == Status.OK else 1


def _cmd_backup(settings: Settings, _args: argparse.Namespace) -> int:
    from app import backup
    from app.scheduler import daily_maintenance

    engine = db.make_engine(settings.database_url)
    now = utcnow()
    try:
        daily_maintenance(_CliDeps(settings, engine), now.astimezone(settings.tz).date(), now)
    finally:
        engine.dispose()
    directory = backup.backup_dir(settings)
    print(f"done: {directory if directory else 'SQLite ではないのでバックアップは省略'}")
    return 0


@dataclass(frozen=True)
class _CliDeps:
    """daily_maintenance が使う分だけの Deps。"""

    settings: Settings
    engine: Engine


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.cli")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("migrate", help="DB を最新のスキーマにする")

    add = sub.add_parser("add", help="1 人登録する (動作確認用)")
    add.add_argument("--name", required=True)
    add.add_argument("--address", required=True, help="都道府県〜番地")
    add.add_argument("--relation", required=True, choices=RELATIONS)
    add.add_argument("--kana")
    add.add_argument("--postal")
    add.add_argument("--address2", help="建物名・部屋番号")
    add.add_argument("--side", choices=SIDES)
    add.add_argument("--note")

    export = sub.add_parser("export", help="スプレッドシートへ書き出す")
    export.add_argument("--force", action="store_true", help="シートの取り込んでいない変更を捨てる")
    sub.add_parser("backup", help="今日のバックアップを作り、削除から日数の過ぎた人を消す")

    search = sub.add_parser("search", help="検索する")
    search.add_argument("query")
    search.add_argument("--limit", type=int, default=50)
    return parser


COMMANDS = {
    "migrate": _cmd_migrate,
    "add": _cmd_add,
    "search": _cmd_search,
    "export": _cmd_export,
    "backup": _cmd_backup,
}


def main(argv: Sequence[str] | None = None, settings: Settings | None = None) -> int:
    args = build_parser().parse_args(argv)
    return COMMANDS[args.command](settings or Settings.from_env(), args)


if __name__ == "__main__":
    raise SystemExit(main())
