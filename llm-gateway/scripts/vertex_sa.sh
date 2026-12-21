#!/usr/bin/env bash
# gateway (litellm) が Vertex AI を呼ぶための専用サービスアカウントと鍵を管理する (README「Vertex AI」)。
#
#   vertex_sa.sh setup   # カスタムロール・SA・付与を作る (何度実行してもよい)
#   vertex_sa.sh rotate  # 新しい鍵を作って config/vertex/vertex-sa.json に置く
#   vertex_sa.sh prune   # 置いてある鍵以外の、この SA の鍵を消す (litellm を作り直してから)
#   vertex_sa.sh status  # 鍵の ID と作成日だけを出す (鍵の中身は出さない)
#
# - 権限は Vertex のモデルを呼ぶ aiplatform.endpoints.predict だけ (roles/aiplatform.user はモデルや
#   データセットの作成・削除まで含むので使わない)。generateContent も埋め込みの predict もこれで足りる
# - 鍵は litellm コンテナにだけ読み取り専用で渡す。アプリは GCP の認証情報を持たない
# - 個人のプロジェクトで組織が無く、鍵の期限を組織ポリシーで強制できないので、rotate を定期的に回す
# - litellm は読んだ認証情報をキャッシュするので、rotate のあと litellm を作り直してから prune する
#   (make vertex-rotate がこの順で行う)
set -euo pipefail

PROJECT="${VERTEX_PROJECT:?VERTEX_PROJECT が必要です}"
SA_ID="sa-llm-gateway-vertex"
SA_EMAIL="${SA_ID}@${PROJECT}.iam.gserviceaccount.com"
ROLE_ID="llmGatewayVertexPredict"
KEY_DIR="${VERTEX_KEY_DIR:-$(cd "$(dirname "$0")/.." && pwd)/config/vertex}"
KEY_FILE="${KEY_DIR}/vertex-sa.json"
# これより古い鍵は status で警告する
MAX_KEY_AGE_DAYS="${MAX_KEY_AGE_DAYS:-90}"

setup() {
  if gcloud iam roles describe "$ROLE_ID" --project "$PROJECT" >/dev/null 2>&1; then
    gcloud iam roles update "$ROLE_ID" --project "$PROJECT" --quiet \
      --permissions aiplatform.endpoints.predict >/dev/null
  else
    gcloud iam roles create "$ROLE_ID" --project "$PROJECT" --quiet \
      --title "LLM gateway Vertex predict" \
      --description "llm-gateway (Mac mini の litellm) が Vertex AI のモデルを呼ぶだけの権限" \
      --permissions aiplatform.endpoints.predict --stage GA >/dev/null
  fi
  if ! gcloud iam service-accounts describe "$SA_EMAIL" --project "$PROJECT" >/dev/null 2>&1; then
    gcloud iam service-accounts create "$SA_ID" --project "$PROJECT" \
      --display-name "llm-gateway Vertex AI" \
      --description "Mac mini の llm-gateway (litellm) 専用。鍵は litellm コンテナにだけ置く" >/dev/null
  fi
  gcloud projects add-iam-policy-binding "$PROJECT" --quiet --condition None \
    --member "serviceAccount:${SA_EMAIL}" --role "projects/${PROJECT}/roles/${ROLE_ID}" >/dev/null
  echo "setup 済み: ${SA_EMAIL} (projects/${PROJECT}/roles/${ROLE_ID})"
}

user_keys() {
  gcloud iam service-accounts keys list --iam-account "$SA_EMAIL" --project "$PROJECT" \
    --managed-by user --format 'value(name.basename(),validAfterTime)'
}

rotate() {
  mkdir -p "$KEY_DIR"
  chmod 700 "$KEY_DIR"
  local tmp
  tmp="$(mktemp "${KEY_DIR}/.vertex-sa.XXXXXX")"
  trap 'rm -f "$tmp"' EXIT
  (umask 077 && gcloud iam service-accounts keys create "$tmp" --iam-account "$SA_EMAIL" \
    --project "$PROJECT" --quiet)
  chmod 600 "$tmp"
  mv "$tmp" "$KEY_FILE"
  trap - EXIT
  echo "新しい鍵: $(key_id_in_file)"
}

key_id_in_file() {
  python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["private_key_id"])' "$KEY_FILE"
}

prune() {
  [ -f "$KEY_FILE" ] || { echo "鍵がありません: ${KEY_FILE}" >&2; exit 1; }
  local keep id created
  keep="$(key_id_in_file)"
  while read -r id created; do
    [ -n "$id" ] && [ "$id" != "$keep" ] || continue
    gcloud iam service-accounts keys delete "$id" --iam-account "$SA_EMAIL" \
      --project "$PROJECT" --quiet
    echo "古い鍵を削除: ${id} (${created})"
  done < <(user_keys)
}

status() {
  local now id created age warn=0
  now="$(date -u +%s)"
  while read -r id created; do
    [ -n "$id" ] || continue
    age=$(( (now - $(python3 -c 'import sys,datetime;print(int(datetime.datetime.fromisoformat(sys.argv[1].replace("Z","+00:00")).timestamp()))' "$created")) / 86400 ))
    echo "${id} 作成 ${created} (${age} 日)"
    [ "$age" -le "$MAX_KEY_AGE_DAYS" ] || warn=1
  done < <(user_keys)
  if [ -f "$KEY_FILE" ]; then
    echo "置いてある鍵: $(key_id_in_file)"
  else
    echo "置いてある鍵: なし (${KEY_FILE})"
  fi
  if [ "$warn" = 1 ]; then
    echo "${MAX_KEY_AGE_DAYS} 日より古い鍵があります。make vertex-rotate で入れ替えてください" >&2
    return 1
  fi
}

case "${1:-}" in
  setup) setup ;;
  rotate) rotate ;;
  prune) prune ;;
  status) status ;;
  *) echo "usage: $0 {setup|rotate|prune|status}" >&2; exit 2 ;;
esac
