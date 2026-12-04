"""Бизнес-логика: напоминания/эскалации (раздел 5.2 ТЗ), дайджесты, отчёты."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
import re

from .repository import (ACTIVE_STATUSES, PRIORITY_LABELS, STATUS_LABELS,
                         Repository, project_label)

STALE_DAYS = 3  # FR-11: задача без обновлений 3+ дня — «зависшая»

TASK_CODE_TEXT_RE = re.compile(
    r"TASK[-\s]?(\d{1,4})|задач\w*[\s№-]*(\d{1,4})"
    r"|(\d{1,4})[-\s]*задач\w*",
    re.IGNORECASE)


def normalize_task_code(s: str | None) -> str | None:
    """«задача 10», «task-10», «10» → «TASK-010»; прочее — как есть (upper)."""
    if not s:
        return None
    s = s.strip()
    m = re.fullmatch(r"(?:TASK[-\s]?)?(\d{1,4})", s, re.IGNORECASE)
    if not m:
        m = re.fullmatch(r"задач\w*[\s№-]*(\d{1,4})", s, re.IGNORECASE)
    if not m:
        m = re.fullmatch(r"(\d{1,4})[-\s]*задач\w*", s, re.IGNORECASE)
    return f"TASK-{int(m.group(1)):03d}" if m else s.upper()


def extract_task_code(text: str) -> str | None:
    """Найти код задачи в свободном тексте: «TASK-003», «задача 10», «task 7»."""
    m = TASK_CODE_TEXT_RE.search(text)
    if not m:
        return None
    num = m.group(1) or m.group(2) or m.group(3)
    return f"TASK-{int(num):03d}"

WEEKDAYS_RU = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]

# ---------------------------------------------------------------- расписания проектов
# Настраиваемая частота проверок исполнения и генерации отчётов (на проект).
FREQUENCY_LABELS = {
    "daily": "1 раз/день",
    "twice_weekly": "2 раза/нед",
    "weekly": "1 раз/нед",
}
# Дни недели срабатывания (0=Пн … 6=Вс)
FREQUENCY_DAYS = {
    "daily": (0, 1, 2, 3, 4),   # будни
    "twice_weekly": (2, 4),     # Ср и Пт
    "weekly": (4,),             # Пт
}
# Глубина периода отчёта
FREQUENCY_PERIOD_DAYS = {"daily": 1, "twice_weekly": 4, "weekly": 7}


def freq_matches(freq: str, day: date) -> bool:
    """Срабатывает ли расписание данной частоты в указанный день."""
    days = FREQUENCY_DAYS.get(freq, FREQUENCY_DAYS["weekly"])
    return day.weekday() in days


# ---------------------------------------------------------------- NL-постановка задач

def find_projects(repo: Repository, query: str) -> list:
    """Проекты, подходящие под запрос: точный код, точное имя, подстрока."""
    q = (query or "").strip().lower()
    if not q:
        return []
    projects = repo.list_projects()
    exact = [p for p in projects
             if p["code"].lower() == q or p["name"].lower() == q]
    if exact:
        return exact
    return [p for p in projects
            if q in p["code"].lower() or q in p["name"].lower()]


def find_assignees(repo: Repository, query: str) -> list:
    """Исполнители по имени (подстрока) или @username (точно).
    Супервайзеры задачами не управляют — в выдачу не попадают."""
    q = (query or "").strip().lower().lstrip("@")
    if not q:
        return []
    users = [u for u in repo.list_users()
             if u["role"] in ("executor", "pm", "admin")]
    exact = [u for u in users if (u["username"] or "").lower() == q]
    if exact:
        return exact
    return [u for u in users if q in u["name"].lower()]



def report_period(freq: str, today: date) -> tuple[date, date]:
    """Период отчёта по частоте: (начало, конец)."""
    days = FREQUENCY_PERIOD_DAYS.get(freq, 7)
    return today - timedelta(days=days), today


# ---------------------------------------------------------------- список участников

def parse_member_list(text: str) -> list[dict]:
    """Разбор списка участников для массового добавления (/addteam).

    Формат строки: «Имя Фамилия, @username, email» — username и email
    необязательны, разделитель «,» или «;», порядок полей после имени
    не важен. Строки с «#» — комментарии. Возвращает список словарей
    {line, name, username, email} или {line, error}.
    """
    results: list[dict] = []
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.replace(";", ",").split(",") if p.strip()]
        if not parts:
            continue
        name_parts = [parts[0]]
        username = email = None
        for p in parts[1:]:
            if p.startswith("@"):
                username = p.lstrip("@")
            elif "@" in p and "." in p:
                email = p
            else:
                name_parts.append(p)  # «Иван, Петров, @ivan» → имя из двух частей
        name = " ".join(name_parts).strip()
        if len(name) < 2:
            results.append({"line": lineno, "error": f"не распознано имя: «{line}»"})
        else:
            results.append({"line": lineno, "name": name,
                            "username": username, "email": email})
    return results


def fmt_date(iso: str) -> str:
    d = date.fromisoformat(iso)
    return f"{d.day:02d}.{d.month:02d}.{d.year}"


# ---------------------------------------------------------------- даты из текста
# Детерминированный разбор относительных дат — не доверяем это LLM
# (модель регулярно ошибается с днями недели).

_WEEKDAY_STEMS = [  # (стем для префиксного матчинга, номер дня: Пн=0)
    ("понедельник", 0), ("вторник", 1), ("сред", 2), ("четверг", 3),
    ("пятниц", 4), ("суббот", 5), ("воскресен", 6),
]
_WEEKDAY_SHORT = {"пн": 0, "вт": 1, "ср": 2, "чт": 3, "пт": 4, "сб": 5, "вс": 6}


def date_hint(text: str, today: date) -> date | None:
    """Извлекает дату из свободного текста: ДД.ММ.ГГГГ, «сегодня», «завтра»,
    «послезавтра», дни недели («к пятнице», «в следующий вторник», «в пт»).

    День недели = ближайшее будущее вхождение (сегодняшний день → сегодня);
    «следующий/следующей/…» — на неделю позже. None, если даты нет.
    """
    import re
    t = (text or "").lower()
    if not t:
        return None

    m = re.search(r"\b(\d{1,2})[.](\d{1,2})[.](\d{4}|\d{2})\b", t)
    if m:
        d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if y < 100:
            y += 2000
        try:
            return date(y, mo, d)
        except ValueError:
            pass

    if "послезавтра" in t:
        return today + timedelta(days=2)
    if "завтра" in t:
        return today + timedelta(days=1)
    if "сегодня" in t:
        return today

    next_week = bool(re.search(r"следующ", t))
    for stem, wd in _WEEKDAY_STEMS:
        if stem in t:
            days = (wd - today.weekday()) % 7
            if next_week:
                days += 7
            return today + timedelta(days=days)
    for short, wd in _WEEKDAY_SHORT.items():
        if re.search(rf"\b{short}\b", t):
            days = (wd - today.weekday()) % 7
            if next_week:
                days += 7
            return today + timedelta(days=days)
    return None


def date_context(today: date) -> str:
    """Шпаргалка для LLM-контекста: какое сегодня число/день недели и
    ближайшие даты всех дней недели — чтобы модель не вычисляла их сама."""
    names = ["понедельник", "вторник", "среда", "четверг",
             "пятница", "суббота", "воскресенье"]
    nearest = []
    for wd, name in enumerate(names):
        d = today + timedelta(days=(wd - today.weekday()) % 7)
        nearest.append(f"{name}={d.isoformat()}")
    return (f"Сегодня: {names[today.weekday()]}, {today.isoformat()} "
            f"(ближайшие дни недели: {', '.join(nearest)}).")


def overdue_days(task, today: date) -> int:
    return (today - date.fromisoformat(task["deadline"])).days


@dataclass
class ReminderEvent:
    """Событие уведомления по матрице раздела 5.2 ТЗ."""
    rtype: str
    task: object
    recipient: str          # 'assignee' | 'pm'
    text: str


def task_line(task, repo: Repository, today: date) -> str:
    assignee = repo.get_user(task["assignee_id"])
    project = repo.get_project(task["project_id"])
    status = STATUS_LABELS.get(task["status"], task["status"])
    od = overdue_days(task, today)
    flag = ""
    if od > 0:
        flag = f"  ⚠️ просрочка {od} дн."
    elif od == 0:
        flag = "  🔥 дедлайн сегодня"
    return (f"{task['code']} — {task['title']}\n"
            f"    {project['name']} · {assignee['name']} · до {fmt_date(task['deadline'])}"
            f" · {status}{flag}")


def evaluate_reminders(repo: Repository, today: date) -> list[ReminderEvent]:
    """Матрица напоминаний и эскалаций (раздел 5.2 ТЗ). Каждое событие — 1 раз в день."""
    events: list[ReminderEvent] = []

    for task in repo.tasks_due_in(2, today):
        events.append(ReminderEvent(
            "due_minus_2", task, "assignee",
            f"📅 Напоминание: до дедлайна 2 дня.\n{task_line(task, repo, today)}\n"
            f"Если всё идёт по плану — просто продолжайте. Проблемы? Ответьте /status {task['code']}"))
    for task in repo.tasks_due_in(1, today):
        events.append(ReminderEvent(
            "due_minus_1", task, "assignee",
            f"⏰ Завтра дедлайн.\n{task_line(task, repo, today)}\n"
            f"Подтвердите готовность: /status {task['code']} или кнопки в запросе завтра."))
    for task in repo.tasks_due_in(0, today):
        events.append(ReminderEvent(
            "due_day", task, "assignee",
            f"🔥 Дедлайн сегодня!\n{task_line(task, repo, today)}\n"
            f"Обновите статус: /status {task['code']}"))  # кнопки добавит бот

    for task in repo.tasks_overdue(today):
        od = overdue_days(task, today)
        if od == 1:
            events.append(ReminderEvent(
                "overdue_1", task, "assignee",
                f"⚠️ Задача просрочена на 1 день.\n{task_line(task, repo, today)}\n"
                f"Обновите статус (/status {task['code']}) или запросите перенос срока."))
        elif od == 2:
            events.append(ReminderEvent(
                "overdue_2", task, "pm",
                f"⚠️ Просрочка 2 дня — требуется внимание.\n{task_line(task, repo, today)}"))
        else:
            events.append(ReminderEvent(
                "overdue_3plus", task, "pm",
                f"🚨 Эскалация: просрочка {od} дн., задача в зоне риска.\n"
                f"{task_line(task, repo, today)}\nРешите: перенести срок, сменить исполнителя, эскалировать."))

    return events


def stale_tasks(repo: Repository, now: datetime) -> list:
    """FR-11: зависшие задачи (без обновлений STALE_DAYS+ дней)."""
    return repo.tasks_stale(STALE_DAYS, now)


# ---------------------------------------------------------------- дайджест

_STATUS_ICONS = {"new": "🆕", "in_progress": "🔨", "on_review": "🔍",
                 "blocked": "⛔", "done": "✅", "cancelled": "❌"}


def _task_update_line(repo: Repository, task, now: datetime) -> str:
    """Последний апдейт по задаче: кто, когда, что (для дайджеста)."""
    last = repo.last_update(task["id"])
    if not last:
        return "обновлений нет"
    try:
        when = datetime.fromisoformat(last["created_at"])
        when_s = when.strftime("%d.%m %H:%M")
    except (TypeError, ValueError):
        when_s = ""
    who = last["user_name"] or "система"
    what = last["comment"] or STATUS_LABELS.get(last["status"], "—")
    if len(what) > 300:
        what = what[:297] + "…"
    return f"{when_s} · {who}: {what}"


def build_daily_digest(repo: Repository, today: date, llm=None) -> str:
    """FR-16: ежедневный дайджест для PM. Задачи сгруппированы по проектам,
    у каждой — статус, исполнитель, дедлайн и последний апдейт.
    LLM (если подключён) пишет резюме дня по фактам; факты всегда только
    из БД (FR-19)."""
    now = datetime.now()
    yesterday = now - timedelta(days=1)
    stale_before = (now - timedelta(days=STALE_DAYS)).strftime(
        "%Y-%m-%d %H:%M:%S")
    lines: list[str] = [
        f"📋 Дайджест за {today.day:02d}.{today.month:02d}.{today.year} "
        f"({WEEKDAYS_RU[today.weekday()]})",
        "",
    ]

    done24 = repo.tasks_completed_since(yesterday)
    created24 = repo.tasks_created_since(yesterday)
    escalations: list = []
    shown_projects = 0

    for project in repo.list_projects():
        active = repo.list_tasks(project_id=project["id"],
                                 statuses=ACTIVE_STATUSES)
        p_done = [t for t in done24 if t["project_id"] == project["id"]]
        p_new = [t for t in created24 if t["project_id"] == project["id"]]
        if not active and not p_done and not p_new:
            continue
        shown_projects += 1

        overdue = [t for t in active
                   if date.fromisoformat(t["deadline"]) < today]
        soon = [t for t in active
                if today <= date.fromisoformat(t["deadline"])
                <= today + timedelta(days=3)]
        stale = [t for t in active if t["updated_at"] < stale_before]
        lines.append(f"▶ {project_label(project)}")
        lines.append(
            f"В работе: {len(active)}"
            + (f" · ⚠️ просрочено: {len(overdue)}" if overdue else "")
            + (f" · 🔥 дедлайн ≤3 дн.: {len(soon)}" if soon else "")
            + (f" · 💤 зависших: {len(stale)}" if stale else ""))

        def sort_key(t):
            d = date.fromisoformat(t["deadline"])
            return (d >= today, d, t["id"])  # просроченные первыми

        for i, t in enumerate(sorted(active, key=sort_key), 1):
            d = date.fromisoformat(t["deadline"])
            assignee = repo.get_user(t["assignee_id"])
            flags = ""
            if d < today:
                od = (today - d).days
                flags = f" · ⚠️ просрочка {od} дн."
                if od >= 3:
                    escalations.append(t)
            elif d <= today + timedelta(days=3):
                flags = f" · 🔥 {'сегодня' if d == today else 'до ' + fmt_date(t['deadline'])}"
            if t["updated_at"] < stale_before:
                flags += " · 💤"
            status = STATUS_LABELS[t["status"]]
            lines.append(f"{i}. {t['code']} — {t['title']}")
            lines.append(
                f"  {_STATUS_ICONS[t['status']]} {status} · "
                f"👤 {assignee['name'] if assignee else '—'} · "
                f"дедлайн {fmt_date(t['deadline'])}{flags}")
            lines.append(f"  💬 {_task_update_line(repo, t, now)}")
        for t in p_done:
            lines.append(f"  ✅ выполнена: {t['code']} — {t['title']}")
        lines.append("")

    if not shown_projects:
        lines.append("Активных проектов и задач нет.")
        lines.append("")

    # Итоговая сводка по портфелю
    lines.append(f"✅ Выполнено за сутки: {len(done24)}"
                 f" · 🆕 новых задач: {len(created24)}")
    if escalations:
        codes = ", ".join(t["code"] for t in escalations)
        lines.append(f"🚨 Требуют внимания (просрочка 3+ дн.): {codes}")

    digest = "\n".join(lines)
    if llm is not None:
        summary = llm.summarize(digest, context="Ежедневный дайджест портфеля проектов")
        if summary:
            digest = digest.replace("\n\n", f"\n\n💬 Резюме дня: {summary}\n\n", 1)
    return digest


# ---------------------------------------------------------------- отчёт

def build_status_report_data(repo: Repository, period_start: date, period_end: date,
                             project_id: int | None = None) -> dict:
    """FR-17/FR-18: данные статус-отчёта (все проекты или один).

    Задачи обогащены атрибутами: assignee_name, created_date, closed_date.
    """
    today = period_end

    def enrich(t) -> dict:
        assignee = repo.get_user(t["assignee_id"])
        author = repo.get_user(t["author_id"])
        d = dict(t)
        d["assignee_name"] = assignee["name"] if assignee else "—"
        d["author_name"] = author["name"] if author else "—"
        d["created_date"] = fmt_date(t["created_at"][:10])
        closed = repo.task_done_at(t["id"]) if t["status"] == "done" else None
        d["closed_date"] = fmt_date(closed[:10]) if closed else "—"
        return d

    projects = []
    scope = ([repo.get_project(project_id)] if project_id
             else repo.list_projects())
    for project in scope:
        if project is None:
            continue
        tasks = repo.list_tasks(project_id=project["id"])
        done = [enrich(t) for t in tasks if t["status"] == "done"
                and t["updated_at"] >= period_start.isoformat()]
        active = [enrich(t) for t in tasks if t["status"] in ACTIVE_STATUSES]
        overdue = [t for t in active if date.fromisoformat(t["deadline"]) < today]
        blockers = []
        for t in active:
            if t["status"] == "blocked":
                last = repo.last_update(t["id"])
                blockers.append((t, last["comment"] if last else ""))
        projects.append({
            "project": project,
            "done": done,
            "active": active,
            "overdue": overdue,
            "blockers": blockers,
        })
    return {
        "period_start": period_start,
        "period_end": period_end,
        "projects": projects,
        "generated_at": datetime.now(),
    }


def report_facts_text(data: dict) -> str:
    """Факты отчёта текстом — вход для LLM-резюме (FR-27)."""
    parts = []
    for block in data["projects"]:
        p = block["project"]
        parts.append(
            f"Проект {p['name']}: выполнено {len(block['done'])}, "
            f"в работе {len(block['active'])}, просрочено {len(block['overdue'])}, "
            f"блокеров {len(block['blockers'])}.")
        for t in block["overdue"]:
            parts.append(f"Просрочена {t['code']} — {t['title']}.")
        for t, comment in block["blockers"]:
            parts.append(f"Блокер {t['code']} — {t['title']}"
                         + (f": {comment}." if comment else "."))
    return "\n".join(parts)


def render_status_report_docx(data: dict, path: str, summary: str | None = None) -> str:
    """Еженедельный отчёт .docx (FR-17). Только данные из БД; LLM — лишь резюме."""
    from docx import Document
    from docx.shared import Pt

    doc = Document()
    style = doc.styles["Normal"]
    style.font.name = "Times New Roman"
    style.font.size = Pt(11)

    doc.add_heading(
        f"Статус-отчёт по проектам: {fmt_date(data['period_start'].isoformat())} — "
        f"{fmt_date(data['period_end'].isoformat())}", level=0)

    if summary:
        intro = doc.add_paragraph()
        intro.add_run("Резюме недели. ").bold = True
        intro.add_run(summary)

    for block in data["projects"]:
        project = block["project"]
        doc.add_heading(f"{project['name']} ({project['code']})", level=1)
        doc.add_paragraph(
            f"Выполнено за период: {len(block['done'])} · "
            f"В работе: {len(block['active'])} · "
            f"Просрочено: {len(block['overdue'])} · "
            f"Заблокировано: {len(block['blockers'])}")

        if block["done"]:
            doc.add_paragraph("Выполнено за период:").bold = True
            table = doc.add_table(rows=1, cols=6)
            table.style = "Light Grid Accent 1"
            hdr = table.rows[0].cells
            for i, h in enumerate(["Код", "Задача", "Исполнитель",
                                   "Поставил", "Создана", "Закрыта"]):
                hdr[i].paragraphs[0].add_run(h).bold = True
            for t in block["done"]:
                c = table.add_row().cells
                c[0].text = t["code"]
                c[1].text = t["title"]
                c[2].text = t["assignee_name"]
                c[3].text = t["author_name"]
                c[4].text = t["created_date"]
                c[5].text = t["closed_date"]
        if block["active"]:
            doc.add_paragraph("В работе:").bold = True
            table = doc.add_table(rows=1, cols=7)
            table.style = "Light Grid Accent 1"
            hdr = table.rows[0].cells
            for i, h in enumerate(["Код", "Задача", "Исполнитель",
                                   "Поставил", "Создана", "Дедлайн",
                                   "Статус"]):
                hdr[i].paragraphs[0].add_run(h).bold = True
            for t in block["active"]:
                c = table.add_row().cells
                c[0].text = t["code"]
                c[1].text = t["title"]
                c[2].text = t["assignee_name"]
                c[3].text = t["author_name"]
                c[4].text = t["created_date"]
                mark = " ⚠️" if date.fromisoformat(
                    t["deadline"]) < data["period_end"] else ""
                c[5].text = fmt_date(t["deadline"]) + mark
                c[6].text = STATUS_LABELS[t["status"]]
        if block["overdue"]:
            for t in block["overdue"]:
                od = overdue_days(t, data["period_end"])
                doc.add_paragraph(
                    f"Просрочено ({od} дн.): {t['code']} — {t['title']} "
                    f"({t['assignee_name']})",
                    style="List Bullet")
        if block["blockers"]:
            for t, comment in block["blockers"]:
                doc.add_paragraph(
                    f"Блокер: {t['code']} — {t['title']} "
                    f"({t['assignee_name']})"
                    + (f" ({comment})" if comment else ""), style="List Bullet")

    doc.add_paragraph(
        f"Сформировано автоматически: {data['generated_at'].strftime('%d.%m.%Y %H:%M')}")
    doc.save(path)
    return path
