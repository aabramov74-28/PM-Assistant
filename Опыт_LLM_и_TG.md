# Опыт подключения LLM и Telegram — памятка для соседних проектов

Собрано на проекте «Ассистент PM» (бот @pub_pm_bot). Проверено в бою: декабрь 2026.
Код-образец: `github.com/aabramov74-28/PM-Assistant` (app/integrations/llm.py, app/bot.py, main.py, app/config.py).

---

## 1. Telegram-бот

### Регистрация (5 минут)
1. В Telegram открыть **@BotFather** → `/newbot`.
2. Задать имя (отображаемое) и username — обязательно заканчивается на `bot` (наш: `pub_pm_bot`).
3. Получить токен вида `8937257924:AAF...` — положить в `.env`: `TELEGRAM_BOT_TOKEN=...`.
4. Полезные настройки BotFather: `/setdescription`, `/setabouttext`, `/setcommands` (меню команд у пользователей).

### Библиотека и запуск
- `python-telegram-bot` v21+ (асинхронная). Точка входа — `main.py`:
  ```python
  builder = Application.builder().token(Settings.TELEGRAM_BOT_TOKEN)
  app = builder.build()
  app.run_polling()   # long polling — проще вебхука, веб-сервер не нужен
  ```
- Polling vs webhook: для внутреннего бота polling достаточно, ноль настройки сети.

### Прокси, если с сервера нет прямого доступа к api.telegram.org
На нашем сервере (РФ) Bot API недоступен напрямую — решён Cloudflare Worker-прокси:
- endpoint: `https://polished-truth-af28.aabramov74.workers.dev` (общий на проекты, см. хэндофф соседнего проекта);
- в коде: `TELEGRAM_BASE_URL` в `.env`, затем
  ```python
  builder = builder.base_url(f"{base}/bot").base_file_url(f"{base}/file/bot")
  ```
- прозрачно: весь трафик Bot API идёт через воркер, токен в URL, как у Telegram.

### Ограничения Telegram, о которые мы споткнулись
- **Бот не может написать пользователю первым** — ни по телефону, ни по username. Решение: ссылки-приглашения `https://t.me/<bot>?start=inv_<токен>`, обрабатываются в `/start` через `context.args`.
- **`update.message` может быть None** (служебные апдейты, редактирование). Обязательный guard в общем обработчике: `if update.message is None or not update.message.text: return`.
- Username у пользователя может отсутствовать — не полагаться на @ник, хранить `telegram_id`.
- Username бота для ссылок брать динамически: `(await context.application.bot.get_me()).username`.

---

## 2. LLM — YandexGPT (Yandex Cloud)

### Подключение (15 минут)
1. Yandex Cloud → нужный каталог → **сервисный аккаунт** с ролью `ai.languageModels.user`.
2. Создать **API-ключ** (вида `AQVN...`) и записать `folder_id` каталога (вида `b1g...`).
3. Тариф — обычный pay-as-you-go за токены, отдельный «тариф» не нужен. Для бота-ассистента расходы копеечные; `yandexgpt-lite` дешевле и для большинства задач достаточен.
4. Настройки в `.env` (OpenAI-совместимый API):
   ```
   LLM_BASE_URL=https://llm.api.cloud.yandex.net/v1
   LLM_API_KEY=AQVN...
   LLM_MODEL=gpt://<folder_id>/yandexgpt/latest
   LLM_FOLDER_ID=<folder_id>
   ```
5. Вызов — обычный `POST {base}/chat/completions`, заголовки:
   `Authorization: Api-Key <ключ>` + `OpenAI-Project: <folder_id>`.
   Схема авторизации в коде определяется автоматически: «yandex» в URL → `Api-Key`, иначе `Bearer` (так что тем же модулем можно подключить OpenAI/прокси).

### Архитектура, которая себя оправдала
- **Промпты — константы** с чёткой JSON-схемой ответа («СТРОГО JSON без markdown-обёрток»), отдельный промпт на каждую задачу: разбор задачи, классификация намерений PM / исполнителя / супервайзера, резюме дня.
- **Жёсткая нормализация ответа в коде**: парсим JSON, приводим коды задач/проектов/людей к справочникам из БД, невалидное действие → `unknown`.
- **Деградация без LLM**: модуль имеет флаг `enabled`; при любой ошибке вызова возвращает `None`, бот продолжает работать на командах и пишет в аудит. LLM — надстройка, не хребет.
- **Детерминированные вещи считает код, не LLM.** Ключевой урок: даты («к пятнице», «завтра») LLM периодически путает — у нас `date_hint()` вычисляет дату из текста кодом и **перекрывает** дату от LLM. То же с кодами задач: «задача 10» → `TASK-010` нормализуется regex'ом.
- **Чистота данных**: LLM любит дублировать («AVTOSDELKA - Онлайн система…» в название проекта). Чистим при сохранении (`clean_project_name`) и на выводе (`project_label`).
- Контекст в промпт: текущая дата и день недели, списки проектов и участников из БД — иначе модель выдумывает.

### Что бы мы сделали сразу
- Тесты на парсер с подменённым HTTP (FakeLLM) — позволяют менять промпты без страха.
- Логировать сырые ответы при не-JSON (`bad_pm_intent_json`) — очень помогает при отладке промптов.

---

## 3. Операционка (чтобы не переоткрывать)

- Все секреты — только `.env` на сервере (не в git); шаблон — `.env.example`.
- Деплой: push в `main` → GitHub Actions → сборка Docker → выкладка на сервер по SSH, ~5 минут. Проверка: `docker inspect -f 'health={{.State.Health.Status}}' <container>`.
- Логи: `docker logs --since 2h <container>` — там видно и вызовы LLM, и Bot API.
- Бэкапы SQLite перед ручными правками БД — копия файла + выгрузка в S3.
- Перед каждым деплоем прогоняем самописные тесты (`tests/test_*.py`, свой раннер `check()`).

## 4. Короткий чек-лист для нового проекта

- [ ] BotFather: бот создан, токен в `.env`
- [ ] Прокси Bot API (если нужен): `TELEGRAM_BASE_URL`
- [ ] Yandex Cloud: сервисный аккаунт + API-ключ + folder_id
- [ ] `LLM_MODEL=gpt://<folder_id>/yandexgpt-lite/latest` (стартовать с lite)
- [ ] Guard на `update.message is None`
- [ ] Деградация без LLM: команды работают всегда
- [ ] Даты и коды — кодом, LLM только смысл
- [ ] Smoke-тест в чате: /start → регистрация → одна осмысленная команда
