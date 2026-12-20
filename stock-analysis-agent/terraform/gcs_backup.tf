# ローカル (Mac mini) の SQLite backup の置き場 (PROPOSAL-0013 のオフサイト backup)。
#
# scripts/local/offsite_backup_launchd.sh が OFFSITE_BACKUP_DIR=gs://<bucket> のとき、
# Mac mini の gcloud (利用者の認証) で backup ファイルを入れる。Cloud Run からは使わない。
# 分析レポートと LINE userId が入るので private のまま (公開アクセス防止を強制)。
# 週 1 回・数十 MB なので Nearline で十分。古い世代は lifecycle で消す。

resource "google_storage_bucket" "backup" {
  project                     = var.project_id
  name                        = local.backup_bucket_name
  location                    = var.region
  storage_class               = "NEARLINE"
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = false
  labels                      = local.labels

  lifecycle_rule {
    condition {
      age = var.backup_retention_days
    }
    action {
      type = "Delete"
    }
  }
}
