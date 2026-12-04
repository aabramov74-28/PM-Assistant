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
from ..repository import project_label
from ..services import date_context, normalize_task_code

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
    '{"action": "digest|report|tasks|projects|unknown", '
    '"project": "код или название проекта из списка, если речь о конкретном '
    'проекте, иначе null"}\n'
    "digest — дайджест/сводка за день («что нового», «дайджест», "
    "«как дела сегодня»); report — статус-отчёт/отчёт за неделю («отчёт», "
    "«выгрузи отчёт»); tasks — список активных задач («какие задачи», "
    "«что в работе»); projects — список проектов («какие проекты», "
    "«активные проекты», «покажи проекты»). Неясный запрос — unknown."
)

PM_INTENT_PROMPT = (
    "Ты — ассистент проектного офиса. PM пишет свободным текстом. "
    "Определи намерение и верни СТРОГО JSON без пояснений и "
    "markdown-обёрток:\n"
    '{"action": "create_task|add_member|remove_member|members|new_project|settings|'
    'digest|report|tasks|mytasks|projects|reschedule|archive_project|'
    'delete_project|restore_project|rename_project|comment_task|set_status|unknown", '
    '"task": {"title": "название" или null, "description": "", '
    '"project": "код или название проекта из списка" или null, '
    '"assignee": "имя или @username из списка, либо self (мне/себе/сам)" '
    "или null, "
    '"deadline": "YYYY-MM-DD" или null, "priority": "low|normal|high"} '
    "или null, "
    '"member": {"name": "имя и фамилия нового участника" или null, '
    '"username": "@username без @" или null, "email": "почта" или null, '
    '"role": "executor|pm|supervisor" или null} или null, '
    '"project_new": {"name": "название нового проекта БЕЗ кода и латиницы" или null, '
    '"code": "код латиницей, если PM его назвал" или null} или null, '
    '"settings": {"project": "проект из списка" или null, '
    '"kind": "check|report" или null, '
    '"frequency": "daily|twice_weekly|weekly" или null} или null, '
    '"reschedule": {"task_code": "TASK-NNN из текста («задача 10» и «по 10 задаче» = TASK-010)" или null, '
    '"deadline": "YYYY-MM-DD" или null} или null, '
    '"comment_task": {"task_code": "TASK-NNN из текста («задача 10» и «по 10 задаче» = TASK-010)" или null} или null, '
    '"rename_name": "новое название проекта (только для rename_project)" '
    "или null, "
    '"set_status": {"task_code": "TASK-NNN из текста («задача 10» и «по 10 задаче» = TASK-010)" '
    'или null, "status_text": "формулировка статуса из текста" или null} '
    "или null, "
    '"project": "проект из списка для report|tasks|archive_project|'
    'delete_project|restore_project|rename_project, иначе null"}\n'
    "create_task — постановка задачи («поставь задачу», «надо сделать X "
    "к пятнице», «Марии подготовить отчёт»); add_member — регистрация "
    "участника («зарегистрируй», «добавь исполнителя», «новый человек "
    "в команде»); remove_member — удаление ошибочно зарегистрированного "
    "участника, ещё не активировавшего аккаунт («удали исполнителя @ivan», "
    "«убери Ивана Петрова из команды», «отмени приглашение», «я ошибся с "
    "участником»); members — список участников/команды («покажи "
    "исполнителей», «кто в команде»); new_project — создание проекта "
    "(«создай проект», «новый проект»); settings — изменение частоты "
    "проверок/отчётов проекта («сделай отчёты по MBANK раз в неделю», "
    "«проверки по FRAUD два раза в неделю»: daily = 1 раз/день/каждый "
    "день, twice_weekly = 2 раза в неделю, weekly = 1 раз в неделю; "
    "kind: check — проверки исполнения, report — отчёты); digest — "
    "дайджест/сводка дня; report — статус-отчёт; tasks — активные задачи "
    "(все или проекта); mytasks — задачи самого PM; projects — список "
    "активных проектов («какие проекты», «покажи проекты», «активные "
    "проекты», «список проектов»); reschedule — перенос срока/даты "
    "существующей задачи («перенеси TASK-003 на пятницу», «сдвинь дедлайн "
    "TASK-001», «поменяй дату по задаче TASK-002 на 10.12.2026»); "
    "archive_project — отправить проект в архив («архивируй проект X», "
    "«проект завершён, убери в архив»); delete_project — удалить проект "
    "с задачами («удали проект X», «проект создан по ошибке»); "
    "restore_project — вернуть проект из архива («восстанови проект X», "
    "«верни из архива»); rename_project — переименовать проект, т.е. "
    "сменить его русское название/описание («переименуй проект X в …», "
    "«название проекта X — …», «поменяй описание проекта X»; новое "
    "название — в rename_name); comment_task — заметка/комментарий к существующей "
    "задаче без смены статуса («добавь заметку по задаче TASK-004», "
    "«отметь в TASK-001», «запиши по TASK-002», «комментарий к TASK-003»); "
    "set_status — PM меняет статус существующей задачи («отметь задачу 6 "
    "выполненной», «задача 3 в работе», «закрой TASK-002», «прими задачу 4», "
    "«задача 5 неактуальна — отмени»). В отличие от comment_task, здесь "
    "статус МЕНЯЕТСЯ. "
    "Неясный запрос — unknown.\n"
    "Правила: только проекты и люди из приведённых списков; даты — от "
    "сегодняшнего дня в контексте; priority — high при «срочно/важно», "
    "low при «несрочно», иначе normal; task заполняй только для "
    "create_task, member — для add_member и remove_member (role: «исполнитель» → "
    "executor, «PM/руководитель проекта» → pm, «супервайзер/наблюдатель» "
    "→ supervisor; неясно — executor), project_new — только для "
    "new_project, settings — только для settings, reschedule — только "
    "для reschedule. "
    "Никаких выдуманных фактов."
)

EXECUTOR_INTENT_PROMPT = (
    "Ты — ассистент проектного офиса. Исполнитель пишет свободным текстом. "
    "Определи намерение и верни СТРОГО JSON без пояснений и "
    "markdown-обёрток:\n"
    '{"action": "extend|mytasks|unknown", '
    '"task_code": "TASK-NNN («задача 10» и «по 10 задаче» = TASK-010)" или null, '
    '"deadline": "YYYY-MM-DD" или null, '
    '"reason": "причина переноса или пустая строка"}\n'
    "extend — просьба перенести срок («перенеси TASK-003 на пятницу», "
    "«не успеваю по TASK-002, нужно ещё 3 дня»); mytasks — «мои задачи», "
    "«что мне делать». Неясный запрос — unknown.\n"
    "Даты — от сегодняшнего дня в контексте. task_code бери только из "
    "текста или списка задач, не выдумывай."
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
        projects_ctx = "; ".join(project_label(p) for p in projects) or "—"
        users_ctx = "; ".join(
            f"{u['name']}" + (f" (@{u['username']})" if u["username"] else "")
            for u in users) or "—"
        context = (
            f"{date_context(today)}\n"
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
        projects_ctx = "; ".join(project_label(p) for p in projects) or "—"
        users_ctx = "; ".join(
            f"{u['name']}" + (f" (@{u['username']})" if u["username"] else "")
            for u in users) or "—"
        context = (
            f"{date_context(today)}\n"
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
        if action not in ("create_task", "add_member", "remove_member",
                          "members", "new_project", "settings", "digest",
                          "rename_project",
                          "report", "tasks", "mytasks", "projects",
                          "reschedule", "archive_project", "delete_project",
                          "restore_project", "comment_task", "set_status",
                          "unknown"):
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
        project_new = parsed.get("project_new")
        if isinstance(project_new, dict):
            project_new = {
                "name": (str(project_new["name"]).strip()
                         if project_new.get("name") else None),
                "code": (str(project_new["code"]).strip().upper()
                         if project_new.get("code") else None),
            }
        else:
            project_new = None
        settings = parsed.get("settings")
        if isinstance(settings, dict):
            s_kind = settings.get("kind")
            s_freq = settings.get("frequency")
            settings = {
                "project": (str(settings["project"]).strip()
                            if settings.get("project") else None),
                "kind": s_kind if s_kind in ("check", "report") else None,
                "frequency": (s_freq if s_freq in
                              ("daily", "twice_weekly", "weekly") else None),
            }
        else:
            settings = None
        reschedule = parsed.get("reschedule")
        if isinstance(reschedule, dict):
            reschedule = {
                "task_code": (normalize_task_code(str(reschedule["task_code"]))
                              if reschedule.get("task_code") else None),
                "deadline": (str(reschedule["deadline"]).strip()
                             if reschedule.get("deadline") else None),
            }
        else:
            reschedule = None
        comment_task = parsed.get("comment_task")
        if isinstance(comment_task, dict):
            comment_task = {
                "task_code": (normalize_task_code(str(comment_task["task_code"]))
                              if comment_task.get("task_code") else None),
            }
        else:
            comment_task = None
        set_status = parsed.get("set_status")
        if isinstance(set_status, dict):
            set_status = {
                "task_code": (normalize_task_code(str(set_status["task_code"]))
                              if set_status.get("task_code") else None),
                "status_text": (str(set_status["status_text"]).strip()
                                if set_status.get("status_text") else None),
            }
        else:
            set_status = None
        return {
            "action": action,
            "task": self._norm_task_fields(task)
                    if isinstance(task, dict) else None,
            "member": member,
            "project_new": project_new,
            "settings": settings,
            "reschedule": reschedule,
            "comment_task": comment_task,
            "set_status": set_status,
            "rename_name": (str(parsed["rename_name"]).strip()
                            if parsed.get("rename_name") else None),
            "project": (str(parsed["project"]).strip()
                        if parsed.get("project") else None),
        }

    def parse_executor_intent(self, text: str, *, today, tasks: list) -> dict | None:
        """Свободный текст исполнителя -> {action, task_code, deadline, reason}.

        actions: extend | mytasks | unknown. None при деградации.
        """
        if not self.enabled:
            return None
        tasks_ctx = "; ".join(
            f"{t['code']} — {t['title']} (до {t['deadline']})"
            for t in tasks) or "—"
        content = self._chat(
            EXECUTOR_INTENT_PROMPT,
            f"{date_context(today)}\n"
            f"Задачи исполнителя: {tasks_ctx}.\n\nТекст: {text}")
        if content is None:
            return None
        parsed = self._extract_json(content)
        if not isinstance(parsed, dict):
            self._log("bad_exec_intent_json", content[:200])
            return None
        action = parsed.get("action")
        if action not in ("extend", "mytasks", "unknown"):
            action = "unknown"
        return {
            "action": action,
            "task_code": (normalize_task_code(str(parsed["task_code"]))
                          if parsed.get("task_code") else None),
            "deadline": (str(parsed["deadline"]).strip()
                         if parsed.get("deadline") else None),
            "reason": str(parsed.get("reason") or ""),
        }

    def parse_supervisor_intent(self, text: str, *, projects: list) -> dict | None:
        """Запрос супервайзера -> {action, project}. None при деградации."""
        if not self.enabled:
            return None
        projects_ctx = "; ".join(project_label(p) for p in projects) or "—"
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
        if action not in ("digest", "report", "tasks", "projects", "unknown"):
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
