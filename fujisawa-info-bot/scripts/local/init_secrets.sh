#!/bin/bash
# ローカル本番の DB パスワードを作り、使うサービスの env にだけ書く (値は画面に出さない)。
#
#   make local-init-secrets
#
# - config/{db,local,etl}.env が無ければ *.env.example から作る
# - 空のキーだけ埋める。既に値があるキーは触らない (DB は初回起動時のパスワードで作られるため)
set -euo pipefail

CONFIG_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../config" && pwd)"

ensure_file() {
  local name="$1"
  if [ ! -f "$CONFIG_DIR/$name" ]; then
    cp "$CONFIG_DIR/$name.example" "$CONFIG_DIR/$name"
    chmod 600 "$CONFIG_DIR/$name"
    echo "作成しました: config/$name"
  fi
}

# file のキーが空 (KEY= のみ) なら value を入れる。キーが無ければ末尾に足す
fill_key() {
  local file="$1" key="$2" value="$3"
  if grep -q "^${key}=." "$file"; then
    return 0
  fi
  local tmp
  tmp="$(mktemp)"
  if grep -q "^${key}=" "$file"; then
    awk -v k="$key" -v v="$value" 'index($0, k "=") == 1 { print k "=" v; next } { print }' "$file" > "$tmp"
  else
    cat "$file" > "$tmp"
    printf '%s=%s\n' "$key" "$value" >> "$tmp"
  fi
  cat "$tmp" > "$file"
  rm -f "$tmp"
  echo "書き込みました: ${key} → ${file##*/}" >&2  # db_value の $(...) に混ざらないよう stderr へ
}

# db.env の値を読む (無ければ作る)
db_value() {
  local key="$1" current
  current="$(grep "^${key}=" "$CONFIG_DIR/db.env" | head -1 | cut -d= -f2-)"
  if [ -z "$current" ]; then
    current="$(openssl rand -hex 24)"
    fill_key "$CONFIG_DIR/db.env" "$key" "$current"
  fi
  printf '%s' "$current"
}

for f in db.env local.env etl.env; do
  ensure_file "$f"
done

db_value POSTGRES_PASSWORD >/dev/null
etl_pw="$(db_value FUJISAWA_ETL_DB_PASSWORD)"
bot_pw="$(db_value FUJISAWA_BOT_DB_PASSWORD)"
fill_key "$CONFIG_DIR/etl.env" FUJISAWA_ETL_DB_PASSWORD "$etl_pw"
fill_key "$CONFIG_DIR/local.env" FUJISAWA_INFO_BOT_CLOUD_SQL_PASSWORD "$bot_pw"
echo "完了しました (値は表示していません)"
