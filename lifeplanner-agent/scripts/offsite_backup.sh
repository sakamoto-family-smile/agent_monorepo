#!/bin/bash
# lifeplanner の DB のバックアップを外部 SSD にコピーする (ホストで動かす。PROPOSAL-0022)。
#
#   LIFEPLANNER_OFFSITE_DIR=/Volumes/Backup/lifeplanner scripts/offsite_backup.sh            # 1 回コピー
#   LIFEPLANNER_OFFSITE_DIR=... scripts/offsite_backup.sh install|uninstall|status           # launchd (毎日 4:50)
#
# コピーするのは data/local/backup/ (backend が 3 時に作る lifeplanner.db の .backup) と
# data/local/archive/ (取り込んだ CSV の原本。DB を作り直すときに使う) だけ。
# 書き込み中の data/local/lifeplanner.db は開かない・コピーしない。
# --delete は付けない (外部 SSD 側には古い世代も残る)。家計の明細なので、外部 SSD は暗号化しておくこと。
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
DATA_DIR="${LIFEPLANNER_LOCAL_DATA_DIR:-$PROJECT_DIR/data/local}"
LABEL="local.lifeplanner.offsite-backup"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
LOG="$DATA_DIR/logs/offsite-backup.log"
DOMAIN="gui/$(id -u)"
DRY_RUN="${DRY_RUN:-}"

copy() {
  : "${LIFEPLANNER_OFFSITE_DIR:?LIFEPLANNER_OFFSITE_DIR (外部 SSD のコピー先) を指定してください}"
  if [ ! -d "$(dirname "$LIFEPLANNER_OFFSITE_DIR")" ]; then
    echo "$(date '+%F %T') コピー先の親ディレクトリがありません (外部 SSD が外れている?): $LIFEPLANNER_OFFSITE_DIR" >&2
    exit 1
  fi
  local flags=(-a --human-readable --itemize-changes '--exclude=*.part')  # .part は作りかけ
  [ -n "$DRY_RUN" ] && flags+=(--dry-run)
  mkdir -p "$LIFEPLANNER_OFFSITE_DIR"
  [ -d "$DATA_DIR/backup" ] || { echo "$(date '+%F %T') $DATA_DIR/backup がありません" >&2; exit 1; }
  rsync "${flags[@]}" "$DATA_DIR/backup/" "$LIFEPLANNER_OFFSITE_DIR/backup/"
  # 一度も取り込んでいなければ archive/ はまだ無い
  if [ -d "$DATA_DIR/archive" ]; then
    rsync "${flags[@]}" "$DATA_DIR/archive/" "$LIFEPLANNER_OFFSITE_DIR/archive/"
  fi
  echo "$(date '+%F %T') copied backup/ and archive/ to $LIFEPLANNER_OFFSITE_DIR${DRY_RUN:+ (dry-run)}"
}

case "${1:-copy}" in
  copy)
    copy
    ;;
  install)
    : "${LIFEPLANNER_OFFSITE_DIR:?LIFEPLANNER_OFFSITE_DIR を指定してください}"
    mkdir -p "$(dirname "$PLIST")" "$(dirname "$LOG")"
    cat > "$PLIST" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array><string>/bin/bash</string><string>$SCRIPT_DIR/offsite_backup.sh</string><string>copy</string></array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>LIFEPLANNER_OFFSITE_DIR</key><string>$LIFEPLANNER_OFFSITE_DIR</string>
    <key>LIFEPLANNER_LOCAL_DATA_DIR</key><string>$DATA_DIR</string>
    <key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string>
  </dict>
  <key>StartCalendarInterval</key>
  <dict><key>Hour</key><integer>4</integer><key>Minute</key><integer>50</integer></dict>
  <key>ProcessType</key><string>Background</string>
  <key>LowPriorityIO</key><true/>
  <key>StandardOutPath</key><string>$LOG</string>
  <key>StandardErrorPath</key><string>$LOG</string>
</dict>
</plist>
PLIST
    launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
    launchctl bootstrap "$DOMAIN" "$PLIST"
    echo "登録しました: $PLIST (毎日 4:50、ログ: $LOG)"
    ;;
  uninstall)
    launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
    rm -f "$PLIST"
    echo "削除しました: $PLIST"
    ;;
  status)
    launchctl print "$DOMAIN/$LABEL" | grep -E "state|last exit|Hour|Minute" || echo "未登録"
    ;;
  *)
    echo "usage: $0 [copy|install|uninstall|status]" >&2
    exit 2
    ;;
esac
