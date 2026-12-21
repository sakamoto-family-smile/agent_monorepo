#!/bin/bash
# 知識ベースの weekly_crawl を launchd で週 1 回動かす (Cloud Scheduler の代わり)。
#
#   scripts/local/etl_launchd.sh install    # 毎週日曜 03:00 (FUJISAWA_ETL_WEEKDAY / FUJISAWA_ETL_HOUR で変更)
#   scripts/local/etl_launchd.sh run        # 手動で 1 回 (launchd もこれを呼ぶ)
#   scripts/local/etl_launchd.sh uninstall
#   scripts/local/etl_launchd.sh status
#
# - make local-etl JOB=weekly_crawl の後に make local-reindex で ivfflat を作り直す (7,000 ページほどなので数秒)
# - 前の回が終わっていなければ動かない (初回の全件クロールは 6〜7 時間かかる)
# - スリープ中に過ぎた回は復帰したときに 1 回動く。ログイン・再起動のたびには動かさない (RunAtLoad なし)
# - config/ops.env に HEALTHCHECK_PING_BASE があれば、成否を fujisawa-weekly_crawl に ping する
#   (ops.env はどのコンテナにも渡さない)
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "$SCRIPT_DIR/../.." && pwd)"
LABEL="local.fujisawa-info-bot.weekly-crawl"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
DATA_DIR="${FUJISAWA_LOCAL_DATA_DIR:-$PROJECT_DIR/data/local}"
LOG="$DATA_DIR/logs/weekly-crawl.log"
LOCK="$DATA_DIR/weekly-crawl.lock"
DOMAIN="gui/$(id -u)"
WEEKDAY="${FUJISAWA_ETL_WEEKDAY:-0}"
HOUR="${FUJISAWA_ETL_HOUR:-3}"

ping_healthcheck() {
  local base
  base="$(grep -E '^HEALTHCHECK_PING_BASE=' "$PROJECT_DIR/config/ops.env" 2>/dev/null | cut -d= -f2- || true)"
  [ -n "$base" ] || return 0
  # Ping key が URL に入るので、URL は表示しない
  curl -fsS -m 10 -o /dev/null "${base%/}/fujisawa-weekly_crawl$1?create=1" || echo "healthcheck ping に失敗しました" >&2
}

fail() {
  echo "$(date '+%F %T') $1" >&2
  ping_healthcheck /fail
  exit 1
}

run_crawl() {
  mkdir -p "$DATA_DIR"
  # mkdir は既にあれば失敗するので、同時に 2 つは動かない
  if ! mkdir "$LOCK" 2>/dev/null; then
    echo "$(date '+%F %T') 前の回がまだ動いています (${LOCK})。今回は飛ばします" >&2
    exit 0
  fi
  trap 'rmdir "$LOCK"' EXIT
  docker info >/dev/null 2>&1 || fail "Docker が動いていません"
  echo "$(date '+%F %T') weekly_crawl を始めます"
  ping_healthcheck /start
  make -C "$PROJECT_DIR" local-etl JOB=weekly_crawl || fail "weekly_crawl に失敗しました"
  make -C "$PROJECT_DIR" local-reindex || fail "索引の作り直しに失敗しました"
  echo "$(date '+%F %T') weekly_crawl が終わりました"
  ping_healthcheck ""
}

case "${1:-}" in
  run)
    run_crawl
    ;;
  install)
    [[ "$WEEKDAY" =~ ^[0-6]$ ]] || { echo "FUJISAWA_ETL_WEEKDAY は 0 (日) 〜 6 (土): $WEEKDAY" >&2; exit 2; }
    [[ "$HOUR" =~ ^([0-9]|1[0-9]|2[0-3])$ ]] || { echo "FUJISAWA_ETL_HOUR は 0〜23: $HOUR" >&2; exit 2; }
    mkdir -p "$(dirname "$PLIST")" "$(dirname "$LOG")"
    cat > "$PLIST" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/bash</string><string>$SCRIPT_DIR/etl_launchd.sh</string><string>run</string>
  </array>
  <key>WorkingDirectory</key><string>$PROJECT_DIR</string>
  <key>EnvironmentVariables</key>
  <dict>
    <!-- Docker Desktop の docker と資格情報ヘルパーは ~/.docker/bin にある -->
    <key>PATH</key><string>$HOME/.docker/bin:/Applications/Docker.app/Contents/Resources/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
    <key>FUJISAWA_LOCAL_DATA_DIR</key><string>$DATA_DIR</string>
  </dict>
  <key>StartCalendarInterval</key>
  <dict><key>Weekday</key><integer>$WEEKDAY</integer><key>Hour</key><integer>$HOUR</integer><key>Minute</key><integer>0</integer></dict>
  <key>ProcessType</key><string>Background</string>
  <key>LowPriorityIO</key><true/>
  <key>StandardOutPath</key><string>$LOG</string>
  <key>StandardErrorPath</key><string>$LOG</string>
</dict>
</plist>
PLIST
    launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
    launchctl bootstrap "$DOMAIN" "$PLIST"
    echo "登録しました: ${PLIST} (曜日 ${WEEKDAY} の ${HOUR}:00、ログ: ${LOG})"
    ;;
  uninstall)
    launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
    rm -f "$PLIST"
    echo "削除しました: $PLIST"
    ;;
  status)
    launchctl print "$DOMAIN/$LABEL" | grep -E "state|last exit|Weekday|Hour|Minute" || echo "未登録"
    ;;
  *)
    echo "usage: $0 run|install|uninstall|status" >&2
    exit 2
    ;;
esac
