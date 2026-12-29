"""Mac 本体と、動いているコンテナの状態を集める (PROPOSAL-0023)。

ホストの launchd から 1 時間ごとに動き、``data/host/snapshots/`` に JSON を置く。
読むだけで、設定の変更・管理者権限の使用・SQLite への書き込みはしない。良し悪しの判定は detection が行う。
"""
