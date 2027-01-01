#!/bin/bash
# Mac とコンテナの状態を 1 回集める (make host-check と launchd から呼ぶ)。引数は src.hostcheck collect に渡す。
#
# netstat はここで動かして渡す。uv の Python のような正式な署名の無いプログラムから起動すると、
# macOS が待ち受けの一覧を空にして返す (エラーにもならない)。Apple の bash からなら全部見える
#
# 引数なし (launchd) のときは、動いているコンテナのイメージの SBOM も作る。新しいイメージが無ければすぐ終わる。
# 片方が失敗しても、もう片方は動かす
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.." || exit 1
/usr/sbin/netstat -anv -p tcp | uv run python -m src.hostcheck collect --netstat-stdin "$@"
status="${PIPESTATUS[1]}"
if [ "$#" -eq 0 ]; then
  uv run python -m src.detection running || status=1
fi
exit "$status"
