"""テーブルの定義 (SQLAlchemy Core)。マイグレーション (migrations/versions) と同じ形を保つ。

SQLite と Postgres の両方で動かすため、方言に固有の型・SQL は使わない。
"""
from __future__ import annotations

import sqlalchemy as sa

metadata = sa.MetaData()

entries = sa.Table(
    "entries",
    metadata,
    sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
    sa.Column("name", sa.Text, nullable=False),
    sa.Column("kana", sa.Text),
    sa.Column("postal_code", sa.Text),
    sa.Column("address1", sa.Text, nullable=False),
    sa.Column("address2", sa.Text),
    sa.Column("relation", sa.Text, nullable=False),
    sa.Column("side", sa.Text),
    sa.Column("note", sa.Text),
    sa.Column("created_by", sa.Text, nullable=False),
    sa.Column("updated_by", sa.Text, nullable=False),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("deleted_at", sa.DateTime(timezone=True)),
    sa.Column("version", sa.Integer, nullable=False, server_default="1"),
)

entry_history = sa.Table(
    "entry_history",
    metadata,
    sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
    sa.Column("entry_id", sa.Integer, sa.ForeignKey("entries.id", ondelete="CASCADE"), nullable=False),
    # create | update | delete | restore | import
    sa.Column("action", sa.Text, nullable=False),
    sa.Column("before", sa.JSON),
    sa.Column("after", sa.JSON),
    sa.Column("changed_by", sa.Text, nullable=False),
    sa.Column("changed_at", sa.DateTime(timezone=True), nullable=False),
)

# LINE の webhookEventId。再送されたイベントを二重に処理しないため
processed_events = sa.Table(
    "processed_events",
    metadata,
    sa.Column("webhook_event_id", sa.Text, primary_key=True),
    sa.Column("processed_at", sa.DateTime(timezone=True), nullable=False),
)

# スプレッドシートへの書き出しの記録 (PR3)。status: ok | blocked | error
exports = sa.Table(
    "exports",
    metadata,
    sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
    sa.Column("requested_by", sa.Text, nullable=False),
    sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("finished_at", sa.DateTime(timezone=True)),
    sa.Column("status", sa.Text, nullable=False),
    sa.Column("row_count", sa.Integer),
    sa.Column("message", sa.Text),
)

# スプレッドシート・CSV からの取り込みの下書き (PR4)。status: preview | applied | expired
imports = sa.Table(
    "imports",
    metadata,
    sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
    sa.Column("source", sa.Text, nullable=False),  # sheet | csv
    sa.Column("status", sa.Text, nullable=False),
    sa.Column("created_by", sa.Text, nullable=False),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("applied_by", sa.Text),
    sa.Column("applied_at", sa.DateTime(timezone=True)),
    sa.Column("summary", sa.JSON),
)

# 1 行ごとの読み取り結果。個人情報を含むので、確定・期限切れのあとは data / raw / matches を消す
import_rows = sa.Table(
    "import_rows",
    metadata,
    sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
    sa.Column("import_id", sa.Integer, sa.ForeignKey("imports.id", ondelete="CASCADE"), nullable=False),
    sa.Column("row_number", sa.Integer, nullable=False),
    sa.Column("kind", sa.Text, nullable=False),  # new | update | unchanged | conflict | duplicate | error
    sa.Column("data", sa.JSON),  # 検証・正規化した入力 (EntryInput)
    sa.Column("raw", sa.JSON),  # 読み取ったままの値 (エラーの表示用)
    sa.Column("entry_id", sa.Integer),  # 更新・競合の相手 / 重複のいちばん近い相手
    sa.Column("version", sa.Integer),  # 更新するときに想定する version
    sa.Column("matches", sa.JSON),  # 重複の候補
    sa.Column("default_action", sa.Text),  # create | update | skip | NULL (人が選ぶ)
    sa.Column("decision", sa.Text),
    sa.Column("message", sa.Text),  # エラーの理由・注意 (個人情報を含めない)
)

# 写真の読み取りの下書き (PR5)。status: ready | expired。
# 個人情報を含むので、期限 (24 時間) が過ぎたら people を消す。写真そのものは保存しない
ocr_drafts = sa.Table(
    "ocr_drafts",
    metadata,
    sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
    sa.Column("created_by", sa.Text, nullable=False),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("status", sa.Text, nullable=False),
    sa.Column("people", sa.JSON),
)
