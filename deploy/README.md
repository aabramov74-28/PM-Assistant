# Деплой Ассистента PM на сервер 153.51.178.239

Схема: GitHub Actions → образ в GHCR → по SSH `docker compose up -d`
в `/opt/pm-assistant`. Домен и Caddy **не нужны** — бот сам ходит
к Telegram API (long polling). Подробности инфраструктуры:
«Хэндофф — инфраструктура для соседних проектов.md».

## Разовая настройка сервера (~10 минут)

```bash
ssh -i <deploy_key> m1-projects@153.51.178.239

# 1. Каталог проекта
mkdir -p /opt/pm-assistant/data

# 2. docker-compose.yml — скопировать из репозитория
#    (scp или вставить содержимое вручную)
nano /opt/pm-assistant/docker-compose.yml

# 3. Боевой .env (секреты НЕ в репозитории!)
nano /opt/pm-assistant/.env
#   TELEGRAM_BOT_TOKEN=...
#   ADMIN_TG_IDS=412264503          # Андрей
#   LLM_BASE_URL=https://llm.api.cloud.yandex.net/v1
#   LLM_API_KEY=...
#   LLM_MODEL=gpt://b1g0s9n77pln1jc13a2r/aliceai-llm-flash/latest
#   LLM_FOLDER_ID=b1g0s9n77pln1jc13a2r
#   TZ=Europe/Moscow
chmod 600 /opt/pm-assistant/.env

# 4. Логин в GHCR (classic PAT Andrew, read:packages)
echo "<GHCR_PULL_TOKEN>" | docker login ghcr.io -u aabramov74-28 --password-stdin

# 5. Первый запуск
cd /opt/pm-assistant && docker compose pull && docker compose up -d

# 6. Проверка
docker compose ps                    # healthy
docker logs --tail 20 pm-assistant-app
#   в логе должно быть: «Ассистент PM запущен. Модули: ..., LLM=on»
```

## Бэкап БД (cron)

```bash
cp backup.sh /opt/pm-assistant/ && chmod +x /opt/pm-assistant/backup.sh
# бакет pm-assistant-backups создать приватным; профиль aws yc — как у Авто.Сделки
crontab -e
#  23 4 * * * /opt/pm-assistant/backup.sh >> /var/log/pm-assistant-backup.log 2>&1
```

## CI/CD (GitHub)

Secrets репозитория (Settings → Secrets and variables → Actions):
`DEPLOY_HOST` = 153.51.178.239 · `DEPLOY_USER` = m1-projects ·
`DEPLOY_SSH_KEY` = приватный deploy-ключ · `GHCR_PULL_TOKEN` = classic PAT.
Variable: `DEPLOY_ENABLED` = true.

Каждый push в main: тесты (140 проверок) → сборка образа в GHCR →
деплой на сервер. Отключить деплой: `DEPLOY_ENABLED` ≠ true
(тесты продолжат ходить).

## Важно

- **Один токен = один процесс.** Пока бот работает на сервере,
  локальный `python main.py` запускать нельзя (конфликт getUpdates).
- SQLite живёт в `/opt/pm-assistant/data/` на хосте — пересоздание
  контейнера данные не теряет.
- Миграции БД идемпотентны и выполняются при старте контейнера.
