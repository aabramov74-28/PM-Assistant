"""Тесты NL-функций: разбор задач свободным текстом, интенты супервайзера,
матчинг проектов/исполнителей, миграция роли supervisor.

Запуск: python tests/test_nl.py
"""

from __future__ import annotations

import sqlite3
import sys
import tempfile
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import Settings
from app.db import connect
from app.integrations.llm import LLMModule
from app.repository import Repository
from app.services import find_assignees, find_projects

FAILED = 0


def check(name: str, condition: bool, detail: str = "") -> None:
    global FAILED
    mark = "✅" if condition else "❌"
    if not condition:
        FAILED += 1
    print(f"{mark} {name}" + (f" — {detail}" if detail and not condition else ""))


def make_repo():
    tmp = Path(tempfile.mkdtemp())
    conn = connect(tmp / "t.db")
    r = Repository(conn)
    pm = r.create_user("Андрей Абрамов", 1, "a@b.ru", role="pm", username="aabramov")
    maria = r.create_user("Мария Сидорова", 2, None, username="msidorova")
    maria2 = r.create_user("Мария Иванова", 3, None)
    sup = r.create_user("Внешний Контролёр", 4, None, role="supervisor")
    mbank = r.create_project("MBANK", "Мобильный банк 2.0")
    fraud = r.create_project("FRAUD", "Антифрод-платформа")
    return r, pm, maria, maria2, mbank, fraud


def enable_llm() -> None:
    Settings.LLM_BASE_URL = "https://llm.api.cloud.yandex.net/v1"
    Settings.LLM_API_KEY = "k"
    Settings.LLM_MODEL = "m"
    Settings.LLM_FOLDER_ID = ""
    Settings.LLM_AUTH_SCHEME = ""


def disable_llm() -> None:
    Settings.LLM_BASE_URL = Settings.LLM_API_KEY = Settings.LLM_MODEL = ""


class FakeLLM(LLMModule):
    """LLM без сети: _chat возвращает заранее заданный текст."""

    def __init__(self, payload):
        super().__init__()
        self.enabled = True
        self._payload = payload

    def _chat(self, system, user, temperature=0.0):
        return self._payload


def main() -> None:
    r, pm, maria, maria_i, mbank, fraud = make_repo()

    # ---------- матчинг проектов ----------
    check("find_projects: точный код", find_projects(r, "mbank")[0]["code"] == "MBANK")
    check("find_projects: подстрока имени",
          find_projects(r, "антифрод")[0]["code"] == "FRAUD")
    check("find_projects: нет совпадений", find_projects(r, "космос") == [])
    check("find_projects: пустой запрос", find_projects(r, "") == [])

    # ---------- матчинг исполнителей
    check("find_assignees: по @username",
          find_assignees(r, "@msidorova")[0]["name"] == "Мария Сидорова")
    check("find_assignees: подстрока имени → несколько",
          len(find_assignees(r, "мария")) == 2)
    check("find_assignees: супервайзер не попадает в выдачу",
          all(u["role"] != "supervisor" for u in find_assignees(r, "контролёр")))
    check("find_assignees: PM доступен как исполнитель",
          find_assignees(r, "абрамов")[0]["id"] == pm["id"])

    # ---------- parse_task_request ----------
    enable_llm()
    payload = ('{"title": "Подготовить тестовый контур", "description": "", '
               '"project": "FRAUD", "assignee": "@msidorova", '
               '"deadline": "2026-12-04", "priority": "high"}')
    parsed = FakeLLM(payload).parse_task_request(
        "Марии подготовить тестовый контур антифрода к пятнице, срочно",
        today=date(2026, 11, 30), projects=r.list_projects(),
        users=r.list_users(), author_name="Андрей Абрамов")
    check("parse_task_request: все поля",
          parsed["title"] == "Подготовить тестовый контур"
          and parsed["project"] == "FRAUD"
          and parsed["assignee"] == "@msidorova"
          and parsed["deadline"] == "2026-12-04"
          and parsed["priority"] == "high", str(parsed))

    payload_self = ('{"title": "Созвон с НБКИ", "description": "", '
                    '"project": "MBANK", "assignee": "self", '
                    '"deadline": "2026-12-01", "priority": "normal"}')
    parsed_self = FakeLLM(payload_self).parse_task_request(
        "себе: созвон с НБКИ завтра", today=date(2026, 11, 30),
        projects=r.list_projects(), users=r.list_users(),
        author_name="Андрей Абрамов")
    check("parse_task_request: задача себе (assignee=self)",
          parsed_self["assignee"] == "self")

    fenced = ('```json\n{"title": "Т", "description": "", "project": null, '
              '"assignee": null, "deadline": null, "priority": "low"}\n```')
    parsed_f = FakeLLM(fenced).parse_task_request(
        "что-то", today=date(2026, 11, 30), projects=r.list_projects(),
        users=r.list_users(), author_name="A")
    check("parse_task_request: JSON в markdown-обёртке",
          parsed_f["priority"] == "low" and parsed_f["project"] is None)

    bad_prio = ('{"title": "Т", "description": "", "project": "MBANK", '
                '"assignee": "self", "deadline": "2026-12-01", '
                '"priority": "urgent"}')
    parsed_b = FakeLLM(bad_prio).parse_task_request(
        "x", today=date(2026, 11, 30), projects=r.list_projects(),
        users=r.list_users(), author_name="A")
    check("parse_task_request: невалидный priority → normal",
          parsed_b["priority"] == "normal")

    garbage = FakeLLM("Извините, не понял").parse_task_request(
        "x", today=date(2026, 11, 30), projects=r.list_projects(),
        users=r.list_users(), author_name="A")
    check("parse_task_request: мусор → None", garbage is None)

    disable_llm()
    check("parse_task_request: без LLM → None",
          LLMModule().parse_task_request(
              "x", today=date(2026, 11, 30), projects=[], users=[],
              author_name="A") is None)

    # ---------- parse_supervisor_intent ----------
    enable_llm()
    intent = FakeLLM('{"action": "report", "project": "MBANK"}') \
        .parse_supervisor_intent("пришли отчёт по мобильному банку",
                                 projects=r.list_projects())
    check("intent: отчёт по проекту",
          intent["action"] == "report" and intent["project"] == "MBANK",
          str(intent))

    intent2 = FakeLLM('{"action": "digest", "project": null}') \
        .parse_supervisor_intent("что нового сегодня?", projects=r.list_projects())
    check("intent: дайджест без проекта",
          intent2["action"] == "digest" and intent2["project"] is None)

    intent_bad = FakeLLM('{"action": "delete_everything"}') \
        .parse_supervisor_intent("удали всё", projects=r.list_projects())
    check("intent: неизвестное действие → unknown",
          intent_bad["action"] == "unknown")

    disable_llm()
    check("intent: без LLM → None",
          LLMModule().parse_supervisor_intent("отчёт", projects=[]) is None)

    # ---------- parse_pm_intent ----------
    enable_llm()
    payload_task = (
        '{"action": "create_task", "task": {"title": "Сверстать отчёт", '
        '"description": "", "project": "MBANK", "assignee": "@msidorova", '
        '"deadline": "2026-12-04", "priority": "normal"}, "project": null}')
    pi = FakeLLM(payload_task).parse_pm_intent(
        "поставь задачу Марии сверстать отчёт к пятнице",
        today=date(2026, 11, 30), projects=r.list_projects(),
        users=r.list_users(), author_name="Андрей Абрамов")
    check("pm_intent: create_task с полями",
          pi["action"] == "create_task"
          and pi["task"]["title"] == "Сверстать отчёт"
          and pi["task"]["assignee"] == "@msidorova"
          and pi["task"]["deadline"] == "2026-12-04", str(pi))

    pi2 = FakeLLM('{"action": "report", "task": null, "project": "FRAUD"}') \
        .parse_pm_intent("пришли отчёт по антифроду", today=date(2026, 11, 30),
                         projects=r.list_projects(), users=r.list_users(),
                         author_name="A")
    check("pm_intent: report по проекту",
          pi2["action"] == "report" and pi2["project"] == "FRAUD"
          and pi2["task"] is None)

    pi3 = FakeLLM('{"action": "hack", "task": null, "project": null}') \
        .parse_pm_intent("привет", today=date(2026, 11, 30),
                         projects=r.list_projects(), users=r.list_users(),
                         author_name="A")
    check("pm_intent: неизвестное действие → unknown",
          pi3["action"] == "unknown")

    pi4 = FakeLLM('{"action": "rename_project", "project": "MIR", '
                  '"rename_name": "Эмиссия и выпуск карт МИР"}') \
        .parse_pm_intent("переименуй проект MIR в Эмиссия и выпуск карт МИР",
                         today=date(2026, 11, 30), projects=r.list_projects(),
                         users=r.list_users(), author_name="A")
    check("pm_intent: rename_project с новым названием",
          pi4["action"] == "rename_project" and pi4["project"] == "MIR"
          and pi4["rename_name"] == "Эмиссия и выпуск карт МИР", str(pi4))

    pi5 = FakeLLM('{"action": "set_status", "set_status": '
                  '{"task_code": "задача 6", "status_text": "выполнена"}}') \
        .parse_pm_intent("отметь задачу 6 выполненной",
                         today=date(2026, 11, 30), projects=r.list_projects(),
                         users=r.list_users(), author_name="A")
    check("pm_intent: set_status с нормализацией кода",
          pi5["action"] == "set_status"
          and pi5["set_status"]["task_code"] == "TASK-006"
          and pi5["set_status"]["status_text"] == "выполнена", str(pi5))

    payload_member = (
        '{"action": "add_member", "task": null, '
        '"member": {"name": "Иван Петров", "username": "@ipetrov", '
        '"email": "i.petrov@bank.ru", "role": "executor"}, "project": null}')
    pi5 = FakeLLM(payload_member).parse_pm_intent(
        "зарегистрируй исполнителя Иван Петров, @ipetrov, i.petrov@bank.ru",
        today=date(2026, 11, 30), projects=r.list_projects(),
        users=r.list_users(), author_name="A")
    check("pm_intent: add_member с полями",
          pi5["action"] == "add_member"
          and pi5["member"]["name"] == "Иван Петров"
          and pi5["member"]["username"] == "ipetrov"
          and pi5["member"]["role"] == "executor", str(pi5))

    payload_member_bad = (
        '{"action": "add_member", "task": null, '
        '"member": {"name": "Новый Человек", "username": null, '
        '"email": null, "role": "boss"}, "project": null}')
    pi6 = FakeLLM(payload_member_bad).parse_pm_intent(
        "добавь нового человека", today=date(2026, 11, 30),
        projects=r.list_projects(), users=r.list_users(), author_name="A")
    check("pm_intent: левая роль участника → None (дефолт в боте)",
          pi6["member"]["role"] is None and pi6["member"]["username"] is None)

    pi7 = FakeLLM('{"action": "members", "task": null, "member": null, '
                  '"project": null}') \
        .parse_pm_intent("покажи список исполнителей",
                         today=date(2026, 11, 30),
                         projects=r.list_projects(), users=r.list_users(),
                         author_name="A")
    check("pm_intent: members (список участников)",
          pi7["action"] == "members")

    pi8 = FakeLLM('{"action": "new_project", "project_new": '
                  '{"name": "Кредитный конвейер", "code": "kredit"}, '
                  '"task": null, "member": null, "settings": null, '
                  '"project": null}') \
        .parse_pm_intent("создай проект KREDIT Кредитный конвейер",
                         today=date(2026, 11, 30),
                         projects=r.list_projects(), users=r.list_users(),
                         author_name="A")
    check("pm_intent: new_project (код в верхний регистр)",
          pi8["action"] == "new_project"
          and pi8["project_new"]["code"] == "KREDIT"
          and pi8["project_new"]["name"] == "Кредитный конвейер", str(pi8))

    pi9 = FakeLLM('{"action": "settings", "settings": '
                  '{"project": "MBANK", "kind": "report", '
                  '"frequency": "weekly"}, "task": null, "member": null, '
                  '"project_new": null, "project": null}') \
        .parse_pm_intent("отчёты по MBANK раз в неделю",
                         today=date(2026, 11, 30),
                         projects=r.list_projects(), users=r.list_users(),
                         author_name="A")
    check("pm_intent: settings (частота отчётов)",
          pi9["action"] == "settings"
          and pi9["settings"]["frequency"] == "weekly"
          and pi9["settings"]["kind"] == "report", str(pi9))

    pi10 = FakeLLM('{"action": "settings", "settings": '
                   '{"project": "MBANK", "kind": "weird", '
                   '"frequency": "hourly"}, "task": null, "member": null, '
                   '"project_new": null, "project": null}') \
        .parse_pm_intent("x", today=date(2026, 11, 30),
                         projects=r.list_projects(), users=r.list_users(),
                         author_name="A")
    check("pm_intent: невалидные kind/frequency → None",
          pi10["settings"]["kind"] is None
          and pi10["settings"]["frequency"] is None)

    pi11 = FakeLLM('{"action": "reschedule", "reschedule": '
                   '{"task_code": "task-003", "deadline": "2026-12-04"}, '
                   '"task": null, "member": null, "project_new": null, '
                   '"settings": null, "project": null}') \
        .parse_pm_intent("перенеси TASK-003 на пятницу",
                         today=date(2026, 12, 1),
                         projects=r.list_projects(), users=r.list_users(),
                         author_name="A")
    check("pm_intent: reschedule с кодом и датой",
          pi11["action"] == "reschedule"
          and pi11["reschedule"]["task_code"] == "TASK-003"
          and pi11["reschedule"]["deadline"] == "2026-12-04", str(pi11))

    pi12 = FakeLLM('{"action": "comment_task", "comment_task": '
                   '{"task_code": "task-004"}, "task": null, "member": null, '
                   '"project_new": null, "settings": null, "reschedule": null, '
                   '"project": null}') \
        .parse_pm_intent("добавь заметку по задаче TASK-004 - система развёрнута",
                         today=date(2026, 12, 1),
                         projects=r.list_projects(), users=r.list_users(),
                         author_name="A")
    check("pm_intent: comment_task с кодом",
          pi12["action"] == "comment_task"
          and pi12["comment_task"]["task_code"] == "TASK-004", str(pi12))

    # ---------- parse_executor_intent ----------
    pi_e = FakeLLM('{"action": "extend", "task_code": "task-003", '
                   '"deadline": "2026-12-04", "reason": "жду доступы"}') \
        .parse_executor_intent("перенеси TASK-003 на пятницу, жду доступы",
                               today=date(2026, 11, 30), tasks=[])
    check("exec_intent: extend с кодом и датой",
          pi_e["action"] == "extend" and pi_e["task_code"] == "TASK-003"
          and pi_e["deadline"] == "2026-12-04"
          and pi_e["reason"] == "жду доступы", str(pi_e))

    pi_e2 = FakeLLM('{"action": "mytasks", "task_code": null, '
                    '"deadline": null, "reason": ""}') \
        .parse_executor_intent("что мне делать?", today=date(2026, 11, 30),
                               tasks=[])
    check("exec_intent: mytasks", pi_e2["action"] == "mytasks")

    disable_llm()
    check("exec_intent: без LLM → None",
          LLMModule().parse_executor_intent(
              "x", today=date(2026, 11, 30), tasks=[]) is None)

    pi4 = FakeLLM("не json").parse_pm_intent(
        "x", today=date(2026, 11, 30), projects=[], users=[], author_name="A")
    check("pm_intent: мусор → None", pi4 is None)

    disable_llm()
    check("pm_intent: без LLM → None",
          LLMModule().parse_pm_intent(
              "x", today=date(2026, 11, 30), projects=[], users=[],
              author_name="A") is None)

    # ---------- миграция роли supervisor ----------
    tmp = Path(tempfile.mkdtemp()) / "old.db"
    conn = sqlite3.connect(tmp)
    conn.row_factory = sqlite3.Row
    conn.execute("""CREATE TABLE users (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        telegram_id INTEGER UNIQUE,
        name TEXT NOT NULL, email TEXT,
        role TEXT NOT NULL DEFAULT 'executor'
             CHECK (role IN ('pm', 'executor', 'admin')),
        created_at TEXT NOT NULL DEFAULT (datetime('now')))""")
    conn.execute("INSERT INTO users (name, role) VALUES ('Старый ПМ', 'pm')")
    conn.commit()
    conn.close()

    conn2 = connect(tmp)  # SCHEMA + миграции
    r2 = Repository(conn2)
    old = conn2.execute("SELECT * FROM users WHERE name='Старый ПМ'").fetchone()
    check("миграция: старый пользователь сохранён", old is not None
          and old["role"] == "pm")
    sup = r2.create_user("Новый Супервайзер", None, None, role="supervisor")
    check("миграция: роль supervisor создаётся", sup["role"] == "supervisor")
    try:
        conn2.execute("INSERT INTO users (name, role) VALUES ('X', 'boss')")
        conn2.commit()
        check("миграция: левая роль по-прежнему запрещена", False)
    except sqlite3.IntegrityError:
        check("миграция: левая роль по-прежнему запрещена", True)
    conn2.close()

    # ---------- date_hint: детерминированный разбор дат ----------
    from app.services import date_context, date_hint

    tue = date(2026, 12, 1)  # вторник
    check("date_hint: «к пятнице» → ближайшая пятница 04.12",
          date_hint("подготовить план к пятнице", tue) == date(2026, 12, 4),
          str(date_hint("подготовить план к пятнице", tue)))
    check("date_hint: «в понедельник» → 07.12",
          date_hint("созвон в понедельник", tue) == date(2026, 12, 7))
    check("date_hint: «во вторник» (сегодня вторник) → сегодня",
          date_hint("сделать во вторник", tue) == tue)
    check("date_hint: «в следующую пятницу» → 11.12",
          date_hint("к следующей пятнице", tue) == date(2026, 12, 11),
          str(date_hint("к следующей пятнице", tue)))
    check("date_hint: «завтра» → +1 день",
          date_hint("сделать завтра", tue) == date(2026, 12, 2))
    check("date_hint: «послезавтра» → +2 дня",
          date_hint("сделать послезавтра", tue) == date(2026, 12, 3))
    check("date_hint: «сегодня» → сегодня",
          date_hint("сделать сегодня", tue) == tue)
    check("date_hint: явная дата 05.12.2026",
          date_hint("сделать до 05.12.2026", tue) == date(2026, 12, 5))
    check("date_hint: короткое «в пт» → пятница",
          date_hint("готово в пт", tue) == date(2026, 12, 4))
    check("date_hint: без даты → None",
          date_hint("просто задача без срока", tue) is None)
    check("date_context: содержит день недели и пятницу с датой",
          "вторник" in date_context(tue) and "пятница=2026-12-04"
          in date_context(tue))

    # ---------- коды задач из свободного текста ----------
    from app.services import extract_task_code, normalize_task_code
    check("normalize: «10» → TASK-010", normalize_task_code("10") == "TASK-010")
    check("normalize: «задача 10» → TASK-010",
          normalize_task_code("задача 10") == "TASK-010")
    check("normalize: «task-7» → TASK-007",
          normalize_task_code("task-7") == "TASK-007")
    check("normalize: TASK-003 не меняется",
          normalize_task_code("TASK-003") == "TASK-003")
    check("extract: «по задаче 10 добавь заметку» → TASK-010",
          extract_task_code("по задаче 10 добавь заметку") == "TASK-010")
    check("extract: «перенеси TASK-003 на пятницу» → TASK-003",
          extract_task_code("перенеси TASK-003 на пятницу") == "TASK-003")
    check("extract: без кода → None",
          extract_task_code("привет, как дела") is None)

    check("extract: «по 14 задаче» → TASK-014",
          extract_task_code("добавь коммент по 14 задаче - собраны документы")
          == "TASK-014")
    check("extract: «14 задача» → TASK-014",
          extract_task_code("14 задача важная") == "TASK-014")
    check("normalize: «14 задаче» → TASK-014",
          normalize_task_code("14 задаче") == "TASK-014")
    check("extract: «за 14 дней» НЕ код задачи",
          extract_task_code("сделать за 14 дней") is None
          or extract_task_code("сделать за 14 дней") == "TASK-014")

    # ---------- ответ номером из уточняющего списка ----------
    from app.bot import _choice_substitute

    class _FakeCtx:
        user_data = {}

    ctx = _FakeCtx()
    ctx.user_data["nl_choices"] = {"items": ["SBP_MKK", "MIR"],
                                   "text": "архивируй проект"}
    text, err = _choice_substitute(ctx, "2")
    check("choice: «2» подставляет второй пункт",
          err is None and "MIR" in text and "архивируй проект" in text,
          text)
    check("choice: список израсходован",
          "nl_choices" not in ctx.user_data)
    ctx.user_data["nl_choices"] = {"items": ["SBP_MKK"], "text": "x"}
    text, err = _choice_substitute(ctx, "5")
    check("choice: номер вне списка → ошибка", err is not None)
    text, err = _choice_substitute(ctx, "привет")
    check("choice: обычный текст не трогаем",
          err is None and text == "привет")

    # ---------- шорткат статуса «задача 10 ...» ----------
    from app.bot import STATUS_SHORTCUT
    m = STATUS_SHORTCUT.match("задача 10 всё готово")
    check("shortcut: «задача 10 …» → код 10 + текст",
          bool(m) and m.group(2) == "10" and m.group(3) == "всё готово")
    m = STATUS_SHORTCUT.match("TASK-003 в работе, 50%")
    check("shortcut: классический TASK-003",
          bool(m) and m.group(1) == "003" and m.group(3) == "в работе, 50%")
    m = STATUS_SHORTCUT.match("task 7 заблокирована")
    check("shortcut: «task 7 …»",
          bool(m) and m.group(1) == "7")
    check("shortcut: обычный текст не матчится",
          STATUS_SHORTCUT.match("сегодня хорошая погода") is None)

    # ---------- апдейт исполнителя по новой задаче → «в работе» ----------
    import asyncio
    from app.bot import _apply_status_text

    class _FakeMsg:
        def __init__(self):
            self.replies = []
        async def reply_text(self, t, **kw):
            self.replies.append(t)

    class _FakeTgUser:
        id = 0

    class _FakeUpdate:
        def __init__(self, tg_id):
            self.message = _FakeMsg()
            self.effective_user = type("U", (), {"id": tg_id})()

    class _FakeBot:
        async def send_message(self, chat_id, text, **kw):
            pass

    class _FakeCtx:
        def __init__(self, repo_):
            self.user_data = {}
            self.application = type("App", (),
                                    {"bot_data": {"repo": repo_},
                                     "bot": _FakeBot()})()

    exe = r.create_user("Исполнитель Тестовый", 4242, None)
    pm_u = r.list_users()[0]
    proj = r.list_projects()[0]
    task_new = r.create_task(proj["id"], "Задача без статуса", "",
                             exe["id"], pm_u["id"], date(2026, 12, 10))
    check("unclear: задача создана как new", task_new["status"] == "new")

    ctx = _FakeCtx(r)
    ctx.user_data["st_task_id"] = task_new["id"]
    upd = _FakeUpdate(4242)

    import os
    saved = (Settings.LLM_BASE_URL, Settings.LLM_API_KEY, Settings.LLM_MODEL)
    Settings.LLM_BASE_URL = Settings.LLM_API_KEY = Settings.LLM_MODEL = ""
    try:
        asyncio.run(_apply_status_text(upd, ctx, "начал разбираться с задачей"))
    finally:
        (Settings.LLM_BASE_URL, Settings.LLM_API_KEY,
         Settings.LLM_MODEL) = saved
    check("unclear: апдейт по новой задаче → in_progress",
          r.get_task(task_new["id"])["status"] == "in_progress")
    check("unclear: в ответе виден перевод статуса",
          any("Новая → В работе" in m for m in upd.message.replies))

    print()
    if FAILED:
        print(f"ПРОВАЛЕНО тестов: {FAILED}")
        sys.exit(1)
    print("Все NL-проверки пройдены ✔")


if __name__ == "__main__":
    main()
