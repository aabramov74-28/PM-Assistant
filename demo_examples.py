"""Генерация примеров дайджеста, напоминаний и статус-отчёта на демо-данных.

Запуск: ./.venv/bin/python demo_examples.py
Реальные функции из app/services.py — вывод идентичен боевому.
"""
from datetime import date, datetime, timedelta
from pathlib import Path
import tempfile

from app.db import connect
from app.repository import Repository
from app.services import (build_daily_digest, build_status_report_data,
                          evaluate_reminders, render_status_report_docx)

TODAY = date(2026, 11, 25)  # среда


class FakeLLM:
    """Заглушка LLM: показывает, как выглядит резюме при подключённой модели."""

    def summarize(self, text: str, context: str = "") -> str:
        return ("Ключевой риск недели — интеграция с бюро кредитных историй "
                "(просрочка 3 дня, эскалация). Антифрод идёт по плану: 2 задачи "
                "закрыты, дедлайн по правилам скоринга — завтра. Рекомендую "
                "сегодня созвониться с Олегом по TASK-004.")


def backdate(repo: Repository, task_id: int, *, updated_days: int | None = None,
             created_days: int | None = None) -> None:
    if updated_days is not None:
        ts = (datetime.now() - timedelta(days=updated_days)).strftime("%Y-%m-%d %H:%M:%S")
        repo.conn.execute("UPDATE tasks SET updated_at=? WHERE id=?", (ts, task_id))
    if created_days is not None:
        ts = (datetime.now() - timedelta(days=created_days)).strftime("%Y-%m-%d %H:%M:%S")
        repo.conn.execute("UPDATE tasks SET created_at=? WHERE id=?", (ts, task_id))
    repo.conn.commit()


def main() -> None:
    tmp = Path(tempfile.mkdtemp())
    conn = connect(tmp / "demo.db")
    r = Repository(conn)

    pm = r.create_user("Андрей Абрамов", 100001, "pm@bank.ru", role="pm", username="aabramov")
    ivan = r.create_user("Иван Петров", 100002, "ivan@bank.ru", username="ipetrov")
    maria = r.create_user("Мария Сидорова", 100003, "maria@bank.ru", username="msidorova")
    oleg = r.create_user("Олег Ким", 100004, "oleg@bank.ru", username="okim")

    mbank = r.create_project("MBANK", "Мобильный банк 2.0")
    fraud = r.create_project("FRAUD", "Антифрод-платформа")
    credit = r.create_project("CREDIT", "Кредитный конвейер")

    def task(project, title, assignee, deadline, status="in_progress", **kw):
        t = r.create_task(project["id"], title, "", assignee["id"], pm["id"],
                          deadline, priority=kw.pop("priority", "normal"))
        if status != "new":
            r.set_status(t["id"], status, assignee["id"], kw.pop("comment", ""))
        for k, v in kw.items():
            backdate(r, t["id"], **{k: v})
        return t

    # Выполненные вчера и на этой неделе
    t1 = task(mbank, "Экран оплаты по QR: код-ревью и мерж", ivan,
              TODAY - timedelta(days=2), status="done")
    backdate(r, t1["id"], updated_days=0, created_days=6)
    t2 = task(fraud, "Тестовый контур: прогон 10 тыс. транзакций", maria,
              TODAY - timedelta(days=1), status="done")
    backdate(r, t2["id"], updated_days=0, created_days=5)

    # Просроченные
    task(credit, "Маппинг полей заявки на скоринг v3", ivan,
         TODAY - timedelta(days=1))
    task(credit, "Интеграция с бюро кредитных историй (НБКИ)", oleg,
         TODAY - timedelta(days=3), priority="high")

    # Дедлайны сегодня / завтра / послезавтра
    task(fraud, "Настройка правил скоринга для P2P-переводов", maria, TODAY,
         priority="high")
    task(mbank, "Макеты экрана «История операций» v2", ivan, TODAY + timedelta(days=1))
    task(credit, "Нагрузочное тестирование API заявок", oleg, TODAY + timedelta(days=2))

    # Зависшая (без обновлений 5 дней)
    task(mbank, "Выбор вендора push-уведомлений", ivan, TODAY + timedelta(days=6),
         updated_days=5, created_days=9)

    # Заблокированная с комментарием
    task(fraud, "Доступ к продуктивным логам для обучения модели", oleg,
         TODAY + timedelta(days=4), status="blocked",
         comment="Ждём согласования ИБ, заявка SEC-2214 висит с 20.11")

    # Новая, созданная сегодня
    task(mbank, "Прототип раздела «Инвестиции»", maria, TODAY + timedelta(days=7),
         status="new")

    # ---- 1. Дайджест ----
    digest_plain = build_daily_digest(r, TODAY)
    digest_llm = build_daily_digest(r, TODAY, llm=FakeLLM())

    # ---- 2. Напоминания ----
    events = evaluate_reminders(r, TODAY)

    # ---- 3. Еженедельный отчёт ----
    data = build_status_report_data(r, TODAY - timedelta(days=7), TODAY)
    out = Path(__file__).parent / "Пример_статус-отчёта.docx"
    render_status_report_docx(
        data, str(out),
        summary=FakeLLM().summarize("", context="Еженедельный статус-отчёт"))

    print("=" * 70)
    print("ДАЙДЖЕСТ (без LLM — как придёт, если модель не настроена)")
    print("=" * 70)
    print(digest_plain)
    print()
    print("=" * 70)
    print("ДАЙДЖЕСТ (с подключённой LLM — добавляется «Резюме дня»)")
    print("=" * 70)
    print(digest_llm)
    print()
    print("=" * 70)
    print("НАПОМИНАНИЯ И ЭСКАЛАЦИИ (что уйдёт сегодня исполнителям и PM)")
    print("=" * 70)
    for e in events:
        who = "исполнителю" if e.recipient == "assignee" else "PM"
        print(f"--- [{e.rtype}] → {who} ---")
        print(e.text)
        print()
    print("=" * 70)
    print(f"ОТЧЁТ: {out}")


if __name__ == "__main__":
    main()
