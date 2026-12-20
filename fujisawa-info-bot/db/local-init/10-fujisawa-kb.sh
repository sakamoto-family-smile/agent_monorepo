#!/bin/bash
# ローカル本番の知識ベース (fujisawa_kb_db) を初期化する。postgres コンテナの初回起動時
# (volume が空のとき) にだけ docker-entrypoint が実行する。
#
# - fujisawa_etl_user: DB とテーブルの所有者 (ETL が書く。Cloud SQL の etl_role 相当)
# - fujisawa_info_bot_user: pages の SELECT だけ (info-bot が読む。consumer_role 相当)
# - スキーマは fujisawa-platform の init_schema.sql をそのまま流す (GCP と同じ定義)
# パスワードは db.env から受け取り、psql の変数で渡す (コマンドラインやログに出さない)
set -euo pipefail

: "${FUJISAWA_ETL_DB_PASSWORD:?db.env に FUJISAWA_ETL_DB_PASSWORD がありません}"
: "${FUJISAWA_BOT_DB_PASSWORD:?db.env に FUJISAWA_BOT_DB_PASSWORD がありません}"

psql -v ON_ERROR_STOP=1 -U postgres -d postgres \
  -v etl_pw="$FUJISAWA_ETL_DB_PASSWORD" -v bot_pw="$FUJISAWA_BOT_DB_PASSWORD" <<'SQL'
CREATE ROLE fujisawa_etl_user LOGIN PASSWORD :'etl_pw';
CREATE ROLE fujisawa_info_bot_user LOGIN PASSWORD :'bot_pw';
CREATE DATABASE fujisawa_kb_db OWNER fujisawa_etl_user;
SQL

# 拡張は superuser で作る。テーブルは ETL のユーザーで作り、所有者にする
psql -v ON_ERROR_STOP=1 -U postgres -d fujisawa_kb_db -c "CREATE EXTENSION IF NOT EXISTS vector"
psql -v ON_ERROR_STOP=1 -U fujisawa_etl_user -d fujisawa_kb_db -f /fujisawa/init_schema.sql

psql -v ON_ERROR_STOP=1 -U fujisawa_etl_user -d fujisawa_kb_db <<'SQL'
REVOKE ALL ON DATABASE fujisawa_kb_db FROM PUBLIC;
GRANT CONNECT ON DATABASE fujisawa_kb_db TO fujisawa_info_bot_user;
GRANT USAGE ON SCHEMA public TO fujisawa_info_bot_user;
GRANT SELECT ON pages TO fujisawa_info_bot_user;
SQL
echo "fujisawa_kb_db を初期化しました"
