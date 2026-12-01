#!/usr/bin/env bash
# Бэкап SQLite-базы Ассистента PM в Yandex Object Storage (S3).
# Крон на сервере: 23 4 * * * /opt/pm-assistant/backup.sh >> /var/log/pm-assistant-backup.log 2>&1
set -euo pipefail

DB=/opt/pm-assistant/data/pm_assistant.db
BUCKET=pm-assistant-backups   # создать приватный бакет (имя глобально уникально!)
STAMP=$(date +%Y%m%d-%H%M%S)
TMP=$(mktemp -d)

# Консистентный снимок без остановки бота
sqlite3 "$DB" ".backup '$TMP/pm_assistant.db'"
gzip "$TMP/pm_assistant.db"

# AWS CLI на сервере настроен профилем yc (см. server-kit Авто.Сделки)
aws --endpoint-url=https://storage.yandexcloud.net s3 cp \
    "$TMP/pm_assistant.db.gz" "s3://$BUCKET/pm_assistant-$STAMP.db.gz"

# Храним последние 30 копий
aws --endpoint-url=https://storage.yandexcloud.net s3 ls "s3://$BUCKET/" \
    | sort | head -n -30 | awk '{print $4}' \
    | while read -r f; do
        aws --endpoint-url=https://storage.yandexcloud.net s3 rm "s3://$BUCKET/$f"
      done

rm -rf "$TMP"
echo "OK: pm_assistant-$STAMP.db.gz"
