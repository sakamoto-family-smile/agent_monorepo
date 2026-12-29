#!/bin/bash
# Mac とコンテナの状態を 1 回集める (make host-check と launchd から呼ぶ)。引数は src.hostcheck collect に渡す。
#
# netstat はここで動かして渡す。uv の Python のような正式な署名の無いプログラムから起動すると、
# macOS が待ち受けの一覧を空にして返す (エラーにもならない)。Apple の bash からなら全部見える
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.." || exit 1
/usr/sbin/netstat -anv -p tcp | uv run python -m src.hostcheck collect --netstat-stdin "$@"
exit "${PIPESTATUS[1]}"
