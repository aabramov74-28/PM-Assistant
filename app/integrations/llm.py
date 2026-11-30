"""LLM-модуль (раздел 5.7 ТЗ): разбор ответов исполнителей и резюме для отчётов.

Провайдер: YandexGPT через OpenAI-совместимый API
(https://llm.api.cloud.yandex.net/v1). Подойдёт и любой другой
OpenAI-совместимый сервис — схема авторизации выбирается автоматически
(Api-Key для Yandex, Bearer для остальных) или через LLM_AUTH_SCHEME.

Без настроек или при любой ошибке — деградированный режим (FR-29):
ответы сохраняются как комментарии, резюме не генерируются,
факты всегда берутся только из базы данных.
"""

from __future__ import annotations

import json
import re

from ..config import Settings

PARSE_PROMPT = (
    "Ты — парсер статусов задач проектного офиса. По ответу исполнителя верни "
    "СТРОГО JSON без пояснений и markdown-обёрток: "
    '{"status": "...", "progress": 0-100 или null, "comment": "..."}. '
    'status — одно из: in_progress, on_review, blocked, done, unclear. '
    "Если статус неясен — unclear. Никаких выдуманных фактов."
)

SUMMARY_PROMPT = (
    "Ты — ассистент проектного офиса. По фактам ниже напиши связное резюме "
    "на русском, 2–3 предложения, деловым тоном. Используй ТОЛЬКО приведённые "
    "факты и числа, ничего не придумывай и не додумывай."
)

TASK_PARSE_PROMPT = (
    "Ты — ассистент проектного офиса. PM ставит задачу свободным текстом. "
    "Извлеки параметры и верни СТРОГО JSON без пояснений и markdown-обёрток:\n"
    '{"title": "короткое название задачи" или null, '
    '"description": "описание или пустая строка", '
    '"project": "код или название проекта из списка" или null, '
    '"assignee": "имя или @username исполнителя из списка, либо self если '
    'PM ставит задачу себе (мне/себе/сам)" или null, '
    '"deadline": "YYYY-MM-DD" или null, '
    '"priority": "low|normal|high"}\n'
    "Правила: используй только проекты и людей из приведённых списков; "
    "даты вычисляй от сегодняшнего дня (он дан в контексте: «завтра» = "
    "следующий день, «в пятницу» = ближайшая будущая пятница); "
    "priority — high только если явно сказано «срочно/важно/высокий», "
    "low если «несрочно/низкий», иначе normal. Никаких выдуманных фактов."
)

SUPERVISOR_INTENT_PROMPT = (
    "Ты — ассистент проектного офиса. Внешний супервайзер пишет запрос "
    "свободным текстом. Определи, что он хочет, и верни СТРОГО JSON без "
    "пояснений и markdown-обёрток:\n"
    '{"action": "digest|report|tasks|unknown", '
    '"project": "код или название проекта из списка, если речь о конкретном '
    'проекте, иначе null"}\n'
    "digest — дайджест/сводка за день («что нового», «дайджест», "
    "«как дела сегодня»); report — статус-отчёт/отчёт за неделю («отчёт», "
    "«выгрузи отчёт»); tasks — список активных задач («какие задачи», "
    "«что в работе»). Неясный запрос — unknown."
)

PM_INTENT_PROMPT = (
    "Ты — ассистент проектного офиса. PM пишет свободным текстом. "
    "Определи намерение и верни СТРОГО JSON без пояснений и "
    "markdown-обёрток:\n"
    '{"action": "create_task|add_member|members|digest|report|tasks|'
    'mytasks|unknown", '
    '"task": {"title": "название" или null, "description": "", '
    '"project": "код или название проекта из списка" или null, '
    '"assignee": "имя или @username из списка, либо self (мне/себе/сам)" '
    "или null, "
    '"deadline": "YYYY-MM-DD" или null, "priority": "low|normal|high"} '
    "или null, "
    '"member": {"name": "имя и фамилия нового участника" или null, '
    '"username": "@username без @" или null, "email": "почта" или null, '
    '"role": "executor|pm|supervisor" или null} или null, '
    '"project": "проект из списка для report|tasks, иначе null"}\n'
    "create_task — постановка задачи («поставь задачу», «надо сделать X "
    "к пятнице», «Марии подготовить отчёт»); add_member — регистрация "
    "участника («зарегистрируй», «добавь исполнителя», «новый человек "
    "в команде»); members — список участников/команды («покажи "
    "исполнителей», «кто в команде», «список участников»); digest — "
    "дайджест/сводка дня; report — статус-отчёт; tasks — активные задачи "
    "(все или проекта); mytasks — задачи самого PM. "
    "Неясный запрос — unknown.\n"
    "Правила: только проекты и люди из приведённых списков; даты — от "
    "сегодняшнего дня в контексте; priority — high при «срочно/важно», "
    "low при «несрочно», иначе normal; task заполняй только для "
    "create_task, member — только для add_member (role: «исполнитель» → "
    "executor, «PM/руководитель проекта» → pm, «супервайзер/наблюдатель» "
    "→ supervisor; неясно — executor). Никаких выдуманных фактов."
)

FALLBACK = {"status": "unclear", "progress": None, "comment": ""}
VALID_STATUSES = ("in_progress", "on_review", "blocked", "done", "unclear")

_JSON_BLOCK = re.compile(r"\{.*\}", re.DOTALL)


class LLMModule:
    def __init__(self, repo=None):
        self.enabled = Settings.llm_enabled()
        self.repo = repo

    def _log(self, what: str, details: str) -> None:
        if self.repo:
            self.repo.audit(f"llm_{what}", None, details)

    # ---------------------------------------------------------------- низкий уровень

    def _chat(self, system: str, user: str, temperature: float = 0.0) -> str | None:
        """Один вызов chat/completions. None при любой ошибке (деградация)."""
        if not self.enabled:
            return None
        try:
            import httpx

            base = Settings.LLM_BASE_URL.rstrip("/")
            scheme = Settings.LLM_AUTH_SCHEME
            if not scheme:
                scheme = "Api-Key" if "yandex" in base else "Bearer"
            headers = {"Authorization": f"{scheme} {Settings.LLM_API_KEY}"}
            if Settings.LLM_FOLDER_ID:
                headers["OpenAI-Project"] = Settings.LLM_FOLDER_ID

            resp = httpx.post(
                f"{base}/chat/completions",
                headers=headers,
                json={
                    "model": Settings.LLM_MODEL,
                    "temperature": temperature,
                    "messages": [
                        {"role": "system", "content": system},
                        {"role": "user", "content": user},
                    ],
                },
                timeout=30,
            )
            resp.raise_for_status()
            return resp.json()["choices"][0]["message"]["content"].strip()
        except Exception as exc:
            self._log("fallback", str(exc)[:200])
            return None

    @staticmethod
    def _extract_json(text: str) -> dict | None:
        """Достаёт JSON-объект из ответа (модели любят оборачивать в ```json)."""
        match = _JSON_BLOCK.search(text)
        if not match:
            return None
        try:
            return json.loads(match.group(0))
        except (json.JSONDecodeError, ValueError):
            return None

    # ---------------------------------------------------------------- сценарии

    def parse_status_reply(self, text: str) -> dict:
        """Свободный текст -> {status, progress, comment}. Никогда не падает."""
        if not self.enabled:
            return {**FALLBACK, "comment": text}
        content = self._chat(PARSE_PROMPT, text)
        if content is None:
            return {**FALLBACK, "comment": text}
        parsed = self._extract_json(content)
        if not isinstance(parsed, dict):
            self._log("bad_json", content[:200])
            return {**FALLBACK, "comment": text}
        status = parsed.get("status", "unclear")
        if status not in VALID_STATUSES:
            status = "unclear"
        progress = parsed.get("progress")
        if not isinstance(progress, int) or not 0 <= progress <= 100:
            progress = None
        return {
            "status": status,
            "progress": progress,
            "comment": str(parsed.get("comment") or text),
        }

    def summarize(self, facts: str, context: str = "") -> str | None:
        """Связное резюме по фактам из БД (FR-27). None при деградации."""
        if not self.enabled:
            return None
        prompt = f"{context}\n\nФакты:\n{facts}" if context else f"Факты:\n{facts}"
        result = self._chat(SUMMARY_PROMPT, prompt, temperature=0.3)
        if result:
            self._log("summarized", context[:100] or "digest")
        return result

    @staticmethod
    def _norm_task_fields(parsed: dict) -> dict:
        """Нормализация полей задачи из ответа модели."""
        priority = parsed.get("priority")
        return {
            "title": (str(parsed["title"]).strip()
                      if parsed.get("title") else None),
            "description": str(parsed.get("description") or ""),
            "project": (str(parsed["project"]).strip()
                        if parsed.get("project") else None),
            "assignee": (str(parsed["assignee"]).strip()
                         if parsed.get("assignee") else None),
            "deadline": (str(parsed["deadline"]).strip()
                         if parsed.get("deadline") else None),
            "priority": priority if priority in ("low", "normal", "high") else "normal",
        }

    def parse_task_request(self, text: str, *, today, projects: list,
                           users: list, author_name: str) -> dict | None:
        """Свободный текст PM -> параметры задачи. None при деградации.

        Возвращает dict с ключами title, description, project, assignee
        (имя/@username либо 'self'), deadline (YYYY-MM-DD), priority.
        Сопоставление с реальными записями БД делает вызывающий код
        (services.find_projects / find_assignees).
        """
        if not self.enabled:
            return None
        projects_ctx = "; ".join(f"{p['code']} — {p['name']}" for p in projects) or "—"
        users_ctx = "; ".join(
            f"{u['name']}" + (f" (@{u['username']})" if u["username"] else "")
            for u in users) or "—"
        context = (
            f"Сегодня: {today.isoformat()}.\n"
            f"PM (автор задачи): {author_name}.\n"
            f"Проекты: {projects_ctx}.\n"
            f"Участники: {users_ctx}.\n\n"
            f"Текст PM: {text}"
        )
        content = self._chat(TASK_PARSE_PROMPT, context)
        if content is None:
            return None
        parsed = self._extract_json(content)
        if not isinstance(parsed, dict):
            self._log("bad_task_json", content[:200])
            return None
        return self._norm_task_fields(parsed)

    def parse_pm_intent(self, text: str, *, today, projects: list,
                        users: list, author_name: str) -> dict | None:
        """Свободный текст PM -> намерение и параметры. None при деградации.

        Возвращает {"action": create_task|digest|report|tasks|mytasks|unknown,
                    "task": <поля задачи|None>, "project": <строка|None>}.
        """
        if not self.enabled:
            return None
        projects_ctx = "; ".join(f"{p['code']} — {p['name']}" for p in projects) or "—"
        users_ctx = "; ".join(
            f"{u['name']}" + (f" (@{u['username']})" if u["username"] else "")
            for u in users) or "—"
        context = (
            f"Сегодня: {today.isoformat()}.\n"
            f"PM: {author_name}.\n"
            f"Проекты: {projects_ctx}.\n"
            f"Участники: {users_ctx}.\n\n"
            f"Текст PM: {text}"
        )
        content = self._chat(PM_INTENT_PROMPT, context)
        if content is None:
            return None
        parsed = self._extract_json(content)
        if not isinstance(parsed, dict):
            self._log("bad_pm_intent_json", content[:200])
            return None
        action = parsed.get("action")
        if action not in ("create_task", "add_member", "members", "digest",
                          "report", "tasks", "mytasks", "unknown"):
            action = "unknown"
        task = parsed.get("task")
        member = parsed.get("member")
        if isinstance(member, dict):
            m_role = member.get("role")
            member = {
                "name": (str(member["name"]).strip()
                         if member.get("name") else None),
                "username": (str(member["username"]).strip().lstrip("@")
                             if member.get("username") else None),
                "email": (str(member["email"]).strip()
                          if member.get("email") else None),
                "role": m_role if m_role in ("executor", "pm",
                                             "supervisor") else None,
            }
        else:
            member = None
        return {
            "action": action,
            "task": self._norm_task_fields(task)
                    if isinstance(task, dict) else None,
            "member": member,
            "project": (str(parsed["project"]).strip()
                        if parsed.get("project") else None),
        }

    def parse_supervisor_intent(self, text: str, *, projects: list) -> dict | None:
        """Запрос супервайзера -> {action, project}. None при деградации."""
        if not self.enabled:
            return None
        projects_ctx = "; ".join(f"{p['code']} — {p['name']}" for p in projects) or "—"
        content = self._chat(
            SUPERVISOR_INTENT_PROMPT,
            f"Проекты: {projects_ctx}.\n\nЗапрос: {text}")
        if content is None:
            return None
        parsed = self._extract_json(content)
        if not isinstance(parsed, dict):
            self._log("bad_intent_json", content[:200])
            return None
        action = parsed.get("action")
        if action not in ("digest", "report", "tasks", "unknown"):
            action = "unknown"
        return {
            "action": action,
            "project": (str(parsed["project"]).strip()
                        if parsed.get("project") else None),
        }

    def healthcheck(self) -> tuple[bool, str]:
        """Проверка живого подключения: для диагностики после заполнения .env."""
        if not self.enabled:
            return False, "Модуль не настроен: заполните LLM_* в .env"
        result = self._chat("Отвечай одним словом.", "работаешь?")
        if result is None:
            return False, "Вызов не прошёл — см. audit_log (llm_fallback)"
        return True, f"OK, ответ модели: {result[:80]}"
