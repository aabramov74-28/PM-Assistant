"""Тесты архивации и удаления проектов.

Запуск: python tests/test_projects.py
"""

from __future__ import annotations

import sys
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.db import connect
from app.repository import (ACTIVE_STATUSES, Repository,
                            clean_project_name, project_label)

FAILED = 0


def check(name: str, condition: bool, detail: str = "") -> None:
    global FAILED
    mark = "✅" if condition else "❌"
    if not condition:
        FAILED += 1
    print(f"{mark} {name}" + (f" — {detail}" if detail and not condition else ""))


def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = Repository(connect(Path(tmp) / "t.db"))
        pm = repo.create_user("PM", 1, "pm@x.ru", role="pm")
        exe = repo.create_user("Исполнитель", 2, None)
        p1 = repo.create_project("AAA", "Проект А")
        p2 = repo.create_project("BBB", "Проект Б")

        # --- очистка названий от дубля кода ---
        check("Название без дубля кода: префикс с разделителем",
              clean_project_name("SBP_MKK", "SBP/MKK СБП для МКК")
              == "СБП для МКК")
        check("Название без дубля кода: «CODE - Название»",
              clean_project_name("AVTOSDELKA",
                                 "AVTOSDELKA - Онлайн система для дилеров")
              == "Онлайн система для дилеров")
        check("Название равно коду -> пусто",
              clean_project_name("AIPMAGENT", "AIPMAGENT") == "")
        check("Название без кода не трогаем",
              clean_project_name("MIR", "Эмиссия карт МИР")
              == "Эмиссия карт МИР")
        p3 = repo.create_project("WW", "WW - Международные карты")
        check("create_project чистит название при сохранении",
              p3["name"] == "Международные карты", p3["name"])
        check("project_label: «CODE — Название»",
              project_label(p3) == "WW — Международные карты",
              project_label(p3))
        p4 = repo.create_project("ZZZ", "ZZZ")
        check("project_label: без названия — только код",
              project_label(p4) == "ZZZ", project_label(p4))
        # --- переименование проекта ---
        renamed = repo.rename_project(p2["id"], "Проект Б — обновлённый", pm["id"])
        check("Переименование: название обновлено",
              renamed["name"] == "Проект Б — обновлённый", renamed["name"])
        check("Переименование: код не изменился", renamed["code"] == "BBB")
        renamed2 = repo.rename_project(p2["id"], "BBB - Проект Б", pm["id"])
        check("Переименование: дубль кода вычищен",
              renamed2["name"] == "Проект Б", renamed2["name"])
        audited = repo.conn.execute(
            "SELECT COUNT(*) c FROM audit_log WHERE action='project_renamed'"
        ).fetchone()["c"]
        check("Переименование: аудит project_renamed", audited >= 2)

        # убрать за собой, чтобы не ломать проверки списков ниже
        repo.delete_project(p3["id"], pm["id"])
        repo.delete_project(p4["id"], pm["id"])

        today = date.today()
        t1 = repo.create_task(p1["id"], "Задача А1", "", exe["id"], pm["id"],
                              today - timedelta(days=1))  # просрочена
        t2 = repo.create_task(p1["id"], "Задача А2", "", exe["id"], pm["id"],
                              today + timedelta(days=2))
        repo.set_status(t2["id"], "in_progress", exe["id"], "начал")
        repo.log_reminder(t2["id"], "due_minus_2")
        repo.create_task(p2["id"], "Задача Б1", "", exe["id"], pm["id"], today)

        # --- миграция: колонка archived_at есть ---
        cols = {row[1] for row in repo.conn.execute("PRAGMA table_info(projects)")}
        check("Миграция: archived_at добавлена", "archived_at" in cols)

        # --- архивация ---
        repo.archive_project(p1["id"], pm["id"])
        codes = [p["code"] for p in repo.list_projects()]
        check("Архив: проект скрыт из list_projects", codes == ["BBB"], str(codes))
        check("Архив: виден в list_archived_projects",
              [p["code"] for p in repo.list_archived_projects()] == ["AAA"])
        check("Архив: include_archived=True возвращает оба",
              len(repo.list_projects(include_archived=True)) == 2)

        check("Архив: задачи скрыты из list_tasks",
              all(t["project_id"] == p2["id"]
                  for t in repo.list_tasks(statuses=ACTIVE_STATUSES)))
        check("Архив: просроченные задачи проекта не всплывают",
              all(t["project_id"] == p2["id"]
                  for t in repo.tasks_overdue(today)))
        check("Архив: include_archived=True возвращает задачи",
              len(repo.list_tasks(project_id=p1["id"],
                                  include_archived=True)) == 2)

        # --- восстановление ---
        repo.unarchive_project(p1["id"], pm["id"])
        check("Восстановление: проект снова активен",
              p1["code"] in [p["code"] for p in repo.list_projects()])
        check("Восстановление: архив пуст",
              repo.list_archived_projects() == [])

        # --- удаление с каскадом ---
        result = repo.delete_project(p1["id"], pm["id"])
        check("Удаление: возвращены code и число задач",
              result["code"] == "AAA" and result["tasks"] == 2, str(result))
        check("Удаление: проекта нет", repo.get_project(p1["id"]) is None)
        check("Удаление: задач не осталось",
              repo.conn.execute("SELECT COUNT(*) FROM tasks WHERE project_id=?",
                                (p1["id"],)).fetchone()[0] == 0)
        check("Удаление: история статусов удалена",
              repo.conn.execute("SELECT COUNT(*) FROM status_updates"
                                ).fetchone()[0] == 0)
        check("Удаление: журнал напоминаний очищен",
              repo.conn.execute("SELECT COUNT(*) FROM reminders_log"
                                ).fetchone()[0] == 0)
        check("Удаление: второй проект не тронут",
              len(repo.list_tasks(project_id=p2["id"])) == 1)
        check("Удаление несуществующего → None",
              repo.delete_project(999999) is None)

        actions = {r["action"] for r in repo.conn.execute(
            "SELECT DISTINCT action FROM audit_log")}
        check("Аудит: archived/restored/deleted зафиксированы",
              {"project_archived", "project_restored", "project_deleted"}
              <= actions, str(actions))

    print()
    if FAILED:
        print(f"ПРОВАЛЕНО тестов: {FAILED}")
        sys.exit(1)
    print("Все проверки проектов пройдены ✔")


if __name__ == "__main__":
    main()
