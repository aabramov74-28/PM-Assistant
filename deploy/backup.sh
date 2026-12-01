#!/usr/bin/env bash
# Ассистент PM — снапшот SQLite + ротация + выгрузка в Yandex Object Storage.
# Крон на хосте (root): 23 4 * * * /opt/pm-assistant/backup.sh >> /var/log/pm-assistant-backup.log 2>&1
set -euo pipefail
cd "$(dirname "$0")"

TS=$(date +%Y%m%d-%H%M%S)
NAME="pm-assistant-${TS}"
mkdir -p backups

echo "[backup] ${TS}: снапшот БД…"
# .backup делает консистентную копию без остановки бота
sqlite3 data/pm_assistant.db ".backup 'backups/${NAME}.db'"
gzip -9 "backups/${NAME}.db"
echo "[backup] ${TS}: backups/${NAME}.db.gz готов"

# Ротация локальных копий: храним 14 дней
find backups -name 'pm-assistant-*.db.gz' -mtime +14 -delete

# Выгрузка в S3 (настройки BACKUP_S3_* в .env)
set -a; [ -f .env ] && . ./.env; set +a
if [ -n "${BACKUP_S3_BUCKET:-}" ]; then
  export AWS_ACCESS_KEY_ID="${BACKUP_S3_ACCESS_KEY:-}"
  export AWS_SECRET_ACCESS_KEY="${BACKUP_S3_SECRET_KEY:-}"
  EP=(--endpoint-url "${BACKUP_S3_ENDPOINT:-https://storage.yandexcloud.net}")
  aws s3 cp --quiet "backups/${NAME}.db.gz" "s3://${BACKUP_S3_BUCKET}/pm-assistant/" "${EP[@]}"
  # Ротация удалённых копий: храним последние 30
  aws s3 ls "s3://${BACKUP_S3_BUCKET}/pm-assistant/" "${EP[@]}" | sort | head -n -30 | awk '{print $4}' \
    | while read -r f; do
        [ -n "$f" ] && aws s3 rm --quiet "s3://${BACKUP_S3_BUCKET}/pm-assistant/$f" "${EP[@]}"
      done
  echo "[backup] ${TS}: выгружено в s3://${BACKUP_S3_BUCKET}/pm-assistant/"
else
  echo "[backup] ${TS}: BACKUP_S3_BUCKET не задан — только локальная копия"
fi
