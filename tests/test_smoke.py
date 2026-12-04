"""Смоук-тест ядра без Telegram: БД, матрица эскалаций, дайджест, отчёт.

Запуск: python tests/test_smoke.py
"""

from __future__ import annotations

import sys
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.db import connect
from app.repository import Repository
from app.services import (build_daily_digest, build_status_report_data,
                          evaluate_reminders, fmt_date,
                          render_status_report_docx)

TODAY = date.today()
FAILED = 0


def check(name: str, condition: bool, detail: str = "") -> None:
    global FAILED
    mark = "✅" if condition else "❌"
    if not condition:
        FAILED += 1
    print(f"{mark} {name}" + (f" — {detail}" if detail and not condition else ""))


def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = Repository(connect(Path(tmp) / "test.db"))

        # --- данные ---
        pm = repo.create_user("Иван Петров", telegram_id=1001,
                              email="pm@example.com", role="pm")
        dev = repo.create_user("Мария Сидорова", telegram_id=1002,
                               email="dev@example.com", role="executor")
        project = repo.create_project("FTX", "Финтех-платформа")

        t_today = repo.create_task(project["id"], "Интеграция с БКИ",
                                   "API скоринга", dev["id"], pm["id"], TODAY)
        t_overdue = repo.create_task(project["id"], "Макет личного кабинета",
                                     "", dev["id"], pm["id"], TODAY - timedelta(days=3))
        t_future = repo.create_task(project["id"], "Настройка CI/CD",
                                    "", dev["id"], pm["id"], TODAY + timedelta(days=2))
        t_stale = repo.create_task(project["id"], "Регламент релизов",
                                   "", dev["id"], pm["id"], TODAY + timedelta(days=10))
        repo.conn.execute("UPDATE tasks SET updated_at=? WHERE id=?",
                          ((datetime.now() - timedelta(days=5))
                           .strftime("%Y-%m-%d %H:%M:%S"), t_stale["id"]))
        repo.conn.commit()

        check("Идентификаторы задач TASK-NNN",
              t_today["code"] == "TASK-001" and t_future["code"] == "TASK-003",
              f"{t_today['code']}, {t_future['code']}")

        # --- матрица эскалаций ---
        events = evaluate_reminders(repo, TODAY)
        types = {(e.rtype, e.task["code"], e.recipient) for e in events}
        check("Напоминание «дедлайн сегодня» исполнителю",
              ("due_day", "TASK-001", "assignee") in types)
        check("Эскалация «просрочка 3+» PM",
              ("overdue_3plus", "TASK-002", "pm") in types)
        check("Напоминание «2 дня до дедлайна»",
              ("due_minus_2", "TASK-003", "assignee") in types)

        # --- идемпотентность журнала напоминаний ---
        repo.log_reminder(t_today["id"], "due_day")
        repo.log_reminder(t_today["id"], "due_day")
        check("Напоминание не дублируется в день",
              repo.reminder_sent_today(t_today["id"], "due_day", TODAY))
        count = repo.conn.execute(
            "SELECT COUNT(*) c FROM reminders_log WHERE task_id=? AND type='due_day'",
            (t_today["id"],)).fetchone()["c"]
        check("В журнале одна запись", count == 1, f"count={count}")

        # --- статусы ---
        repo.set_status(t_today["id"], "in_progress", dev["id"],
                        comment="в работе, 50%", progress=50)
        task = repo.get_task(t_today["id"])
        check("Смена статуса", task["status"] == "in_progress")
        last = repo.last_update(t_today["id"])
        check("Комментарий сохранён", last["comment"] == "в работе, 50%")

        # --- заметка без смены статуса ---
        before = repo.get_task(t_today["id"])["updated_at"]
        import time as _time; _time.sleep(1.1)  # updated_at — с секундной точностью
        repo.add_comment(t_today["id"], pm["id"],
                         "система развёрнута на стенде")
        note = repo.last_update(t_today["id"])
        check("Заметка: текст сохранён, статус не менялся",
              note["comment"] == "система развёрнута на стенде"
              and note["status"] is None
              and repo.get_task(t_today["id"])["status"] == "in_progress")
        check("Заметка: updated_at обновлён (задача «свежая»)",
              repo.get_task(t_today["id"])["updated_at"] > before)
        audited = repo.conn.execute(
            "SELECT COUNT(*) c FROM audit_log WHERE action='task_commented'"
        ).fetchone()["c"]
        check("Заметка: аудит task_commented", audited == 1)

        # --- заметка по новой задаче переводит её в работу ---
        check("Заметка: статус новой задачи до заметки = new",
              repo.get_task(t_future["id"])["status"] == "new")
        repo.add_comment(t_future["id"], dev["id"], "начал настройку")
        check("Заметка: new → in_progress автоматически",
              repo.get_task(t_future["id"])["status"] == "in_progress")
        audited = repo.conn.execute(
            "SELECT COUNT(*) c FROM audit_log WHERE action='status_changed'"
            " AND details LIKE '%авто по заметке%'").fetchone()["c"]
        check("Заметка: автоперевод зафиксирован в аудите", audited == 1)

        # --- перенос срока ---
        repo.set_deadline(t_overdue["id"], TODAY + timedelta(days=5), pm["id"])
        task = repo.get_task(t_overdue["id"])
        check("Перенос срока",
              task["deadline"] == (TODAY + timedelta(days=5)).isoformat()
              and task["extension_pending"] == 0)
        # вернуть дедлайн обратно: задача должна остаться просроченной для дайджеста
        repo.set_deadline(t_overdue["id"], TODAY - timedelta(days=3), pm["id"])

        # --- дайджест: структура по проектам ---
        digest = build_daily_digest(repo, TODAY)
        check("Дайджест: шапка с датой и днём недели",
              digest.startswith("📋 Дайджест за "))
        check("Дайджест: задачи под проектом",
              "▶ FTX — Финтех-платформа" in digest
              and "В работе: 4" in digest)
        check("Дайджест: статус и исполнитель у задачи",
              "🔨 В работе · 👤 Мария Сидорова" in digest)
        check("Дайджест: последний апдейт у задачи",
              "💬" in digest and "система развёрнута на стенде" in digest)
        check("Дайджест: просрочка с числом дней",
              "⚠️ просрочка 3 дн." in digest)
        check("Дайджест: дедлайн сегодня помечен",
              "🔥 сегодня" in digest)
        check("Дайджест: зависшая помечена 💤 и видна",
              "💤" in digest and "TASK-004" in digest)
        check("Дайджест: сводка портфеля",
              "Выполнено за сутки" in digest and "новых задач" in digest)
        check("Дайджест: эскалации кодами",
              "🚨 Требуют внимания (просрочка 3+ дн.): TASK-002" in digest)

        # --- отчёт docx ---
        repo.set_status(t_today["id"], "done", pm["id"])
        data = build_status_report_data(
            repo, TODAY - timedelta(days=7), TODAY)
        out = str(Path(tmp) / "report.docx")
        render_status_report_docx(data, out)
        check("Отчёт .docx создан", Path(out).stat().st_size > 5000)

        # --- атрибуты задач в отчёте ---
        done_tasks = [t for b in data["projects"] for t in b["done"]]
        t_done = next(t for t in done_tasks if t["code"] == "TASK-001")
        check("Отчёт: исполнитель у задачи",
              t_done["assignee_name"] == "Мария Сидорова")
        check("Отчёт: автор у задачи",
              t_done["author_name"] == "Иван Петров")
        check("Отчёт: дата создания заполнена",
              t_done["created_date"] == fmt_date(TODAY.isoformat()))
        check("Отчёт: дата закрытия заполнена",
              t_done["closed_date"] != "—", t_done["closed_date"])
        active_tasks = [t for b in data["projects"] for t in b["active"]]
        t_act = next(t for t in active_tasks if t["code"] == "TASK-003")
        check("Отчёт: у активной задачи закрытие «—»",
              t_act["closed_date"] == "—" and t_act["assignee_name"])

        # --- LLM fallback (без настроек) ---
        from app.config import Settings
        from app.integrations.llm import LLMModule
        saved = (Settings.LLM_BASE_URL, Settings.LLM_API_KEY,
                 Settings.LLM_MODEL, Settings.LLM_FOLDER_ID,
                 Settings.LLM_AUTH_SCHEME)
        Settings.LLM_BASE_URL = Settings.LLM_API_KEY = Settings.LLM_MODEL = ""
        Settings.LLM_FOLDER_ID = Settings.LLM_AUTH_SCHEME = ""
        try:
            parsed = LLMModule(repo).parse_status_reply("всё почти готово")
        finally:
            (Settings.LLM_BASE_URL, Settings.LLM_API_KEY,
             Settings.LLM_MODEL, Settings.LLM_FOLDER_ID,
             Settings.LLM_AUTH_SCHEME) = saved
        check("LLM деградация: unclear + комментарий",
              parsed["status"] == "unclear" and parsed["comment"])

        # --- почта без настроек ---
        from app.integrations.mailer import Mailer
        mailer = Mailer(repo)
        check("Почта деградация: send -> False, пишется в аудит",
              mailer.send("x@example.com", "Тест", "текст") is False)
        audited = repo.conn.execute(
            "SELECT COUNT(*) c FROM audit_log WHERE action='mail_skipped'"
        ).fetchone()["c"]
        check("Аудит почтового пропуска", audited >= 1)

        # --- аудит ---
        total_audit = repo.conn.execute(
            "SELECT COUNT(*) c FROM audit_log").fetchone()["c"]
        check("Журнал аудита наполняется", total_audit >= 5,
              f"записей: {total_audit}")

    print()
    if FAILED:
        print(f"ПРОВАЛЕНО тестов: {FAILED}")
        sys.exit(1)
    print("Все проверки пройдены ✔")


if __name__ == "__main__":
    main()
