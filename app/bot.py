"""Telegram-бот: регистрация, управление задачами, статусы, отчёты (раздел 5.1 ТЗ)."""

from __future__ import annotations

import logging
import re
from datetime import date, datetime

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application, CallbackQueryHandler, CommandHandler, ContextTypes,
    ConversationHandler, MessageHandler, filters,
)

from .config import Settings
from .integrations.calendar_sync import CalendarSync
from .integrations.llm import LLMModule
from .repository import (ACTIVE_STATUSES, PRIORITY_LABELS, ROLE_LABELS,
                         STATUS_LABELS, Repository, project_label)
from .services import (FREQUENCY_LABELS, TASK_CODE_TEXT_RE,
                       build_daily_digest,
                       build_status_report_data, date_hint, find_assignees,
                       extract_task_code, find_projects, fmt_date,
                       parse_member_list, task_line)

log = logging.getLogger(__name__)

# Состояния диалогов
REG_NAME, REG_EMAIL, REG_ROLE = range(3)
(NT_PROJECT, NT_TITLE, NT_DESC, NT_ASSIGNEE, NT_DEADLINE, NT_PRIORITY) = range(10, 16)
ST_TEXT = 20
AM_NAME, AM_USERNAME, AM_EMAIL, AM_ROLE = range(30, 34)
AT_LIST, AT_ROLE = range(40, 42)
NL_CLARIFY, NL_CONFIRM = range(50, 52)

TASK_CODE = re.compile(r"^TASK-\d{3,}$", re.IGNORECASE)
SELF_WORDS = {"self", "me", "мне", "себе", "сам", "сама", "myself"}


# ---------------------------------------------------------------- helpers

def repo(context: ContextTypes.DEFAULT_TYPE) -> Repository:
    return context.application.bot_data["repo"]


def current_user(update: Update, context: ContextTypes.DEFAULT_TYPE):
    return repo(context).get_user_by_tg(update.effective_user.id)


def is_pm(user, tg_id: int) -> bool:
    return bool(user and user["role"] in ("pm", "admin")) or tg_id in Settings.ADMIN_TG_IDS


def is_supervisor(user) -> bool:
    """Внешний супервайзер: только чтение (дайджесты, отчёты, списки задач)."""
    return bool(user and user["role"] == "supervisor")


def can_read_reports(user, tg_id: int) -> bool:
    return is_pm(user, tg_id) or is_supervisor(user)


async def notify_pms(app: Application, text: str,
                     reply_markup: InlineKeyboardMarkup | None = None) -> None:
    r: Repository = app.bot_data["repo"]
    for pm in r.list_users():
        if pm["role"] in ("pm", "admin") and pm["telegram_id"]:
            try:
                await app.bot.send_message(pm["telegram_id"], text,
                                           reply_markup=reply_markup)
            except Exception as exc:
                log.warning("Не удалось уведомить PM %s: %s", pm["id"], exc)


def parse_deadline(text: str) -> date | None:
    for fmt in ("%d.%m.%Y", "%d.%m.%y", "%Y-%m-%d"):
        try:
            return datetime.strptime(text.strip(), fmt).date()
        except ValueError:
            continue
    return None


# ---------------------------------------------------------------- /start

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    user = current_user(update, context)
    if user:
        await update.message.reply_text(
            f"Вы уже зарегистрированы как {user['name']} ({user['role']}).\n"
            f"Команды: /mytasks, /status, /help")
        return ConversationHandler.END
    # Активация по ссылке-приглашению от PM: /start inv_<token>
    if context.args and context.args[0].startswith("inv_"):
        invited = repo(context).get_user_by_invite(context.args[0][4:])
        if invited:
            repo(context).link_telegram(
                invited["id"], update.effective_user.id,
                username=update.effective_user.username)
            await update.message.reply_text(
                f"✅ Аккаунт активирован: {invited['name']} ({invited['role']}).\n"
                f"Теперь вы будете получать задачи и напоминания. "
                f"Команды: /mytasks, /status, /help")
            await notify_pms(
                context.application,
                f"✅ {invited['name']} активировал(а) аккаунт по приглашению.")
            return ConversationHandler.END
        await update.message.reply_text(
            "Ссылка-приглашение недействительна или уже использована. "
            "Зарегистрируемся обычным способом — введите имя и фамилию:")
        return REG_NAME
    await update.message.reply_text(
        "Здравствуйте! Я — Ассистент PM проектного офиса.\n"
        "Для регистрации введите ваше имя и фамилию:")
    return REG_NAME


async def reg_name(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data["reg_name"] = update.message.text.strip()
    await update.message.reply_text("Ваш корпоративный e-mail (или «-», чтобы пропустить):")
    return REG_EMAIL


async def reg_email(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    email = update.message.text.strip()
    context.user_data["reg_email"] = None if email == "-" else email
    keyboard = [[
        InlineKeyboardButton("Исполнитель", callback_data="reg_role:executor"),
        InlineKeyboardButton("PM", callback_data="reg_role:pm"),
    ]]
    await update.message.reply_text(
        "Ваша роль:", reply_markup=InlineKeyboardMarkup(keyboard))
    return REG_ROLE


async def reg_role(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    role = query.data.split(":", 1)[1]
    tg_id = update.effective_user.id
    if tg_id in Settings.ADMIN_TG_IDS:
        role = "admin"
    user = repo(context).create_user(
        name=context.user_data["reg_name"],
        telegram_id=tg_id,
        email=context.user_data["reg_email"],
        role=role,
        username=update.effective_user.username,
    )
    await query.edit_message_text(
        f"✅ Регистрация завершена: {user['name']}, роль «{user['role']}».\n"
        f"Команды: /mytasks, /status, /help")
    return ConversationHandler.END


# ---------------------------------------------------------------- /newproject

async def newproject(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Админ/PM: /newproject CODE Название проекта"""
    user = current_user(update, context)
    if not is_pm(user, update.effective_user.id):
        await update.message.reply_text("Команда доступна PM и администратору.")
        return
    if len(context.args) < 2:
        await update.message.reply_text("Формат: /newproject CODE Название проекта")
        return
    code, name = context.args[0].upper(), " ".join(context.args[1:])
    try:
        project = repo(context).create_project(code, name)
    except Exception:
        await update.message.reply_text(f"Проект с кодом {code} уже существует.")
        return
    await update.message.reply_text(f"✅ Проект создан: {project_label(project)}")


# ------------------------------------------------- /addmember (PM приглашает)

async def addmember_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """PM регистрирует участника заранее; участник активируется по ссылке."""
    user = current_user(update, context)
    if not is_pm(user, update.effective_user.id):
        await update.message.reply_text("Добавлять участников может PM. /start для регистрации.")
        return ConversationHandler.END
    await update.message.reply_text(
        "Добавление участника проекта.\nИмя и фамилия (или /cancel):")
    return AM_NAME


async def am_name(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data["am_name"] = update.message.text.strip()
    await update.message.reply_text(
        "Его @username в Telegram (или «-», если не знаете):")
    return AM_USERNAME


async def am_username(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = update.message.text.strip()
    context.user_data["am_username"] = None if text == "-" else text.lstrip("@")
    await update.message.reply_text("Корпоративный e-mail (или «-», чтобы пропустить):")
    return AM_EMAIL


async def am_email(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = update.message.text.strip()
    context.user_data["am_email"] = None if text == "-" else text
    keyboard = [[
        InlineKeyboardButton("Исполнитель", callback_data="am_role:executor"),
        InlineKeyboardButton("PM", callback_data="am_role:pm"),
        InlineKeyboardButton("Супервайзер", callback_data="am_role:supervisor"),
    ]]
    await update.message.reply_text(
        "Роль (супервайзер — внешний наблюдатель: только дайджесты и отчёты):",
        reply_markup=InlineKeyboardMarkup(keyboard))
    return AM_ROLE


async def am_role(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    pm = current_user(update, context)
    user = repo(context).create_invited_user(
        name=context.user_data["am_name"],
        role=query.data.split(":", 1)[1],
        author_id=pm["id"] if pm else None,
        username=context.user_data["am_username"],
        email=context.user_data["am_email"],
    )
    bot_username = (await context.application.bot.get_me()).username
    link = f"https://t.me/{bot_username}?start=inv_{user['invite_token']}"
    uname = f"@{user['username']}" if user["username"] else "username не указан"
    await query.edit_message_text(
        f"✅ Участник добавлен: {user['name']} ({user['role']}, {uname}).\n\n"
        f"Отправьте ему ссылку-приглашение — по ней аккаунт привяжется "
        f"автоматически (бот не может написать первым):\n{link}\n\n"
        f"До активации напоминания будут приходить на e-mail, если он указан.")
    return ConversationHandler.END


# ------------------------------------------------- /addteam (массово)

async def addteam_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """PM добавляет команду списком: по одному участнику на строку."""
    user = current_user(update, context)
    if not is_pm(user, update.effective_user.id):
        await update.message.reply_text("Добавлять участников может PM.")
        return ConversationHandler.END
    await update.message.reply_text(
        "Отправьте список участников — по одному на строку:\n"
        "«Имя Фамилия, @username, email» (username и email необязательны).\n\n"
        "Пример:\n"
        "Мария Сидорова, @msidorova, m.sidorova@company.ru\n"
        "Алексей Ким\n"
        "Игорь Волков, i.volkov@company.ru\n\n"
        "Строки с # игнорируются. Отмена: /cancel")
    return AT_LIST


async def at_list(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    parsed = parse_member_list(update.message.text)
    valid = [p for p in parsed if "error" not in p]
    errors = [p for p in parsed if "error" in p]
    if not valid:
        await update.message.reply_text(
            "Не удалось распознать ни одного участника. Проверьте формат "
            "и попробуйте ещё раз (или /cancel).")
        return AT_LIST
    context.user_data["at_members"] = valid
    if errors:
        await update.message.reply_text(
            "⚠️ Строки пропущены:\n" + "\n".join(p["error"] for p in errors))
    keyboard = [[
        InlineKeyboardButton("Исполнители", callback_data="at_role:executor"),
        InlineKeyboardButton("PM", callback_data="at_role:pm"),
        InlineKeyboardButton("Супервайзеры", callback_data="at_role:supervisor"),
    ]]
    await update.message.reply_text(
        f"Распознано участников: {len(valid)}. Роль для всех:",
        reply_markup=InlineKeyboardMarkup(keyboard))
    return AT_ROLE


async def at_role(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    role = query.data.split(":", 1)[1]
    r = repo(context)
    pm = current_user(update, context)
    bot_username = (await context.application.bot.get_me()).username
    lines, skipped = [], []
    for m in context.user_data["at_members"]:
        # дедупликация: по username, затем по e-mail
        if m["username"] and r.get_user_by_username(m["username"]):
            skipped.append(f"{m['name']} — @{m['username']} уже зарегистрирован")
            continue
        if m["email"] and r.get_user_by_email(m["email"]):
            skipped.append(f"{m['name']} — {m['email']} уже зарегистрирован")
            continue
        user = r.create_invited_user(
            name=m["name"], role=role,
            author_id=pm["id"] if pm else None,
            username=m["username"], email=m["email"])
        lines.append(f"{user['name']}:\nhttps://t.me/{bot_username}?start=inv_{user['invite_token']}")
    text = f"✅ Добавлено: {len(lines)}. Ссылки-приглашения:\n\n" + "\n\n".join(lines)
    if skipped:
        text += "\n\n⚠️ Пропущены (уже есть):\n" + "\n".join(skipped)
    await query.edit_message_text(text)
    return ConversationHandler.END


# ---------------------------------------------------------------- /newtask

async def newtask_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    user = current_user(update, context)
    if not is_pm(user, update.effective_user.id):
        await update.message.reply_text("Создавать задачи может PM. /start для регистрации.")
        return ConversationHandler.END
    projects = repo(context).list_projects()
    if not projects:
        await update.message.reply_text(
            "Нет ни одного проекта. Создайте: /newproject CODE Название")
        return ConversationHandler.END
    keyboard = [[InlineKeyboardButton(f"{project_label(p)}",
                                      callback_data=f"nt_project:{p['id']}")]
                for p in projects]
    await update.message.reply_text("Выберите проект:",
                                    reply_markup=InlineKeyboardMarkup(keyboard))
    return NT_PROJECT


async def nt_project(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    context.user_data["nt_project_id"] = int(query.data.split(":")[1])
    await query.edit_message_text("Название задачи:")
    return NT_TITLE


async def nt_title(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data["nt_title"] = update.message.text.strip()
    await update.message.reply_text("Описание (или «-», чтобы пропустить):")
    return NT_DESC


async def nt_desc(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = update.message.text.strip()
    context.user_data["nt_desc"] = "" if text == "-" else text
    author = current_user(update, context)
    users = [u for u in repo(context).list_users() if u["role"] in ("executor", "pm")]
    keyboard = []
    if author:  # PM может ставить задачу самому себе
        keyboard.append([InlineKeyboardButton(
            "👤 Себе", callback_data=f"nt_assignee:{author['id']}")])
    keyboard += [[InlineKeyboardButton(
        u["name"] if u["telegram_id"] else f"{u['name']} ⏳",
        callback_data=f"nt_assignee:{u['id']}")]
        for u in users if not author or u["id"] != author["id"]]
    await update.message.reply_text("Исполнитель:",
                                    reply_markup=InlineKeyboardMarkup(keyboard))
    return NT_ASSIGNEE


async def nt_assignee(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    context.user_data["nt_assignee_id"] = int(query.data.split(":")[1])
    await query.edit_message_text("Дедлайн (ДД.ММ.ГГГГ):")
    return NT_DEADLINE


async def nt_deadline(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    deadline = parse_deadline(update.message.text)
    if not deadline:
        await update.message.reply_text(
            "Не понял дату. Введите в формате ДД.ММ.ГГГГ, например 30.11.2026:")
        return NT_DEADLINE
    context.user_data["nt_deadline"] = deadline
    keyboard = [[
        InlineKeyboardButton("Низкий", callback_data="nt_prio:low"),
        InlineKeyboardButton("Обычный", callback_data="nt_prio:normal"),
        InlineKeyboardButton("Высокий", callback_data="nt_prio:high"),
    ]]
    await update.message.reply_text("Приоритет:",
                                    reply_markup=InlineKeyboardMarkup(keyboard))
    return NT_PRIORITY


async def _create_and_notify(update: Update, context: ContextTypes.DEFAULT_TYPE,
                             *, project_id: int, title: str, description: str,
                             assignee_id: int, deadline: date,
                             priority: str) -> None:
    """Общее завершение постановки задачи: создание, календарь, уведомление."""
    r = repo(context)
    author = current_user(update, context)
    task = r.create_task(
        project_id=project_id, title=title, description=description,
        assignee_id=assignee_id, author_id=author["id"],
        deadline=deadline, priority=priority,
    )
    # FR-21: событие в календаре (если модуль настроен)
    calendar = CalendarSync(r)
    assignee = r.get_user(task["assignee_id"])
    project = r.get_project(task["project_id"])
    event_id = calendar.upsert_task_event(task, assignee["name"], project)
    if event_id:
        r.set_calendar_event(task["id"], event_id)

    if update.callback_query:
        await update.callback_query.edit_message_text(
            f"✅ Задача создана:\n{task_line(task, r, date.today())}")
    else:
        await update.message.reply_text(
            f"✅ Задача создана:\n{task_line(task, r, date.today())}")
    if assignee["telegram_id"] and assignee["id"] != author["id"]:
        try:
            await context.application.bot.send_message(
                assignee["telegram_id"],
                f"📌 Вам назначена задача:\n{task_line(task, r, date.today())}\n"
                f"Описание: {task['description'] or '—'}\n"
                f"Обновить статус: /status {task['code']}")
        except Exception as exc:
            log.warning("Уведомление исполнителю не доставлено: %s", exc)


async def nt_priority(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    await _create_and_notify(
        update, context,
        project_id=context.user_data["nt_project_id"],
        title=context.user_data["nt_title"],
        description=context.user_data["nt_desc"],
        assignee_id=context.user_data["nt_assignee_id"],
        deadline=context.user_data["nt_deadline"],
        priority=query.data.split(":")[1],
    )
    return ConversationHandler.END


# ------------------------------------------------- /task (свободный текст)

async def task_nl_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """PM ставит задачу человеческим языком: /task <текст>.
    LLM разбирает текст; недостающее уточняется диалогом."""
    user = current_user(update, context)
    if not is_pm(user, update.effective_user.id):
        await update.message.reply_text("Создавать задачи может PM.")
        return ConversationHandler.END
    if not repo(context).list_projects():
        await update.message.reply_text(
            "Нет ни одного проекта. Создайте: /newproject CODE Название")
        return ConversationHandler.END
    if not Settings.llm_enabled():
        await update.message.reply_text(
            "Разбор свободного текста требует подключённой LLM "
            "(не настроена: см. README → «Подключение LLM»). "
            "Пока используйте пошаговый мастер: /newtask")
        return ConversationHandler.END
    text = " ".join(context.args).strip() if context.args else ""
    if not text:
        await update.message.reply_text(
            "Опишите задачу свободным текстом, например:\n"
            "«Марии подготовить тестовый контур антифрода к пятнице, срочно»\n"
            "«себе: созвон с НБКИ завтра в рамках кредитного конвейера»\n\n"
            "Отмена: /cancel")
        context.user_data["nl_text"] = ""
        return NL_CLARIFY
    context.user_data["nl_text"] = text
    return await _nl_parse_and_reply(update, context)


async def nl_clarify(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Ответ PM на уточняющий вопрос: дополняем исходный текст и перепарсиваем."""
    addition = update.message.text.strip()
    addition, err = _choice_substitute(context, addition)
    if err:
        await update.message.reply_text(err)
        return NL_CLARIFY
    base = context.user_data.get("nl_text", "")
    context.user_data["nl_text"] = f"{base}. {addition}" if base else addition
    return await _nl_parse_and_reply(update, context)


def _save_choices(context: ContextTypes.DEFAULT_TYPE, items: list[str],
                  source_text: str) -> None:
    """Запомнить пункты уточняющего списка, чтобы принять ответ номером («2»)."""
    if items:
        context.user_data["nl_choices"] = {"items": items, "text": source_text}


def _choice_substitute(context: ContextTypes.DEFAULT_TYPE,
                       text: str) -> tuple[str, str | None]:
    """Ответ номером пункта списка -> (исходный текст + подстановка, None).

    Если текст не номер — возвращает (text, None) без изменений.
    Если номер вне списка — (text, сообщение_об_ошибке).
    """
    if not re.fullmatch(r"\d{1,2}", text.strip()):
        return text, None
    choice = context.user_data.pop("nl_choices", None)
    if not choice:
        return text, None
    idx = int(text) - 1
    if 0 <= idx < len(choice["items"]):
        return (f"{choice['text']}, имелось в виду: {choice['items'][idx]}",
                None)
    return text, "Нет пункта с таким номером — уточните текстом."


def _nl_resolve(context: ContextTypes.DEFAULT_TYPE, parsed: dict,
                author, source_text: str = "") -> tuple[dict, str | None]:
    """Сопоставление разобранного LLM черновика с БД.
    Возвращает (параметры задачи, текст уточняющего вопроса|None).
    source_text — исходный текст PM: даты из него («к пятнице») считаются
    детерминированно и имеют приоритет над датой, вычисленной LLM."""
    r = repo(context)
    params: dict = {"priority": parsed["priority"],
                    "description": parsed["description"]}
    hint = date_hint(source_text, date.today()) if source_text else None

    title = parsed["title"]
    if not title:
        return params, "Как назовём задачу? (короткое название)"
    params["title"] = title

    if not parsed["project"]:
        projects = r.list_projects()
        listing = "\n".join(f"{i}. {project_label(p)}"
                            for i, p in enumerate(projects, 1))
        _save_choices(context, [p["code"] for p in projects], source_text)
        return params, (f"К какому проекту отнести задачу?\n{listing}\n"
                        f"Можно ответить номером.")
    found = find_projects(r, parsed["project"])
    if not found:
        projects = r.list_projects()
        listing = "\n".join(f"{i}. {project_label(p)}"
                            for i, p in enumerate(projects, 1))
        _save_choices(context, [p["code"] for p in projects], source_text)
        return params, (f"Проект «{parsed['project']}» не найден. "
                        f"Уточните:\n{listing}\nМожно ответить номером.")
    if len(found) > 1:
        listing = "\n".join(f"{i}. {project_label(p)}"
                            for i, p in enumerate(found, 1))
        _save_choices(context, [p["code"] for p in found], source_text)
        return params, (f"Подходит несколько проектов, уточните:\n{listing}\n"
                        f"Можно ответить номером.")
    params["project_id"] = found[0]["id"]

    if not parsed["assignee"]:
        return params, ("Кому назначить задачу? (имя, @username "
                        "или «себе»)")
    if parsed["assignee"].strip().lower() in SELF_WORDS:
        params["assignee_id"] = author["id"]
    else:
        found_u = find_assignees(r, parsed["assignee"])
        if not found_u:
            return params, (f"Исполнитель «{parsed['assignee']}» не найден "
                            f"среди участников. Уточните имя или @username "
                            f"(или «себе»).")
        if len(found_u) > 1:
            listing = "\n".join(f"{i}. {u['name']}"
                                + (f" (@{u['username']})" if u["username"] else "")
                                for i, u in enumerate(found_u, 1))
            _save_choices(context, [u["name"] for u in found_u], source_text)
            return params, (f"Найдено несколько человек, уточните:\n{listing}\n"
                            f"Можно ответить номером.")
        params["assignee_id"] = found_u[0]["id"]

    if not parsed["deadline"] and not hint:
        return params, "Какой дедлайн? (ДД.ММ.ГГГГ или «завтра», «в пятницу»)"
    if hint:
        # дата из исходного текста, посчитанная кодом, — надёжнее LLM
        params["deadline"] = hint
        return params, None
    try:
        params["deadline"] = date.fromisoformat(parsed["deadline"])
    except ValueError:
        parsed_human = parse_deadline(parsed["deadline"])
        if parsed_human:
            params["deadline"] = parsed_human
        else:
            return params, ("Не понял дату дедлайна. Введите ДД.ММ.ГГГГ "
                            "или «завтра», «в пятницу».")
    return params, None


async def _nl_show_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE,
                           params: dict, author) -> int:
    """Черновик задачи с кнопками подтверждения (общий для /task и NL)."""
    context.user_data.pop("nl_choices", None)
    r = repo(context)
    context.user_data["nl_params"] = params
    project = r.get_project(params["project_id"])
    assignee = r.get_user(params["assignee_id"])
    keyboard = [[
        InlineKeyboardButton("✅ Создать", callback_data="nl_confirm:yes"),
        InlineKeyboardButton("❌ Отмена", callback_data="nl_confirm:no"),
    ]]
    await update.message.reply_text(
        f"Проверьте задачу:\n\n"
        f"📌 {params['title']}\n"
        f"Проект: {project_label(project)}\n"
        f"Исполнитель: {assignee['name']}"
        f"{' (вы)' if assignee['id'] == author['id'] else ''}\n"
        f"Дедлайн: {fmt_date(params['deadline'].isoformat())}\n"
        f"Приоритет: {PRIORITY_LABELS[params['priority']]}\n"
        f"Описание: {params['description'] or '—'}",
        reply_markup=InlineKeyboardMarkup(keyboard))
    return NL_CONFIRM


async def _nl_parse_and_reply(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    r = repo(context)
    author = current_user(update, context)
    llm = LLMModule(r)
    users = [u for u in r.list_users() if u["role"] in ("executor", "pm", "admin")]
    parsed = llm.parse_task_request(
        context.user_data["nl_text"], today=date.today(),
        projects=r.list_projects(), users=users, author_name=author["name"])
    if parsed is None:
        await update.message.reply_text(
            "LLM не смогла разобрать текст. Попробуйте переформулировать "
            "или используйте пошаговый мастер: /newtask")
        return ConversationHandler.END
    params, question = _nl_resolve(context, parsed, author,
                                   source_text=context.user_data.get("nl_text", ""))
    if question:
        await update.message.reply_text(f"❓ {question}")
        return NL_CLARIFY
    return await _nl_show_confirm(update, context, params, author)


async def nl_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    if query.data.endswith(":no"):
        await query.edit_message_text("Отменено. Задача не создана.")
        return ConversationHandler.END
    params = context.user_data["nl_params"]
    await _create_and_notify(
        update, context,
        project_id=params["project_id"], title=params["title"],
        description=params["description"], assignee_id=params["assignee_id"],
        deadline=params["deadline"], priority=params["priority"])
    return ConversationHandler.END


# ---------------------------------------------------------------- просмотр

def format_task_list(tasks, r: Repository) -> str:
    if not tasks:
        return "Задач нет."
    return "\n\n".join(f"{i}. {task_line(t, r, date.today())}"
                        for i, t in enumerate(tasks, 1))


def format_project_list(r: Repository) -> str:
    """Активные проекты с частотой контроля и числом активных задач."""
    projects = r.list_projects()
    if not projects:
        return "Проектов нет. Создайте: /newproject CODE Название"
    lines = []
    for i, p in enumerate(projects, 1):
        n_active = len(r.list_tasks(project_id=p["id"],
                                    statuses=ACTIVE_STATUSES))
        lines.append(
            f"{i}. {project_label(p)}\n"
            f"  задач в работе: {n_active} · проверки: "
            f"{FREQUENCY_LABELS[p['check_frequency']]} · отчёты: "
            f"{FREQUENCY_LABELS[p['report_frequency']]}")
    return (f"🗂 Активные проекты ({len(projects)}):\n\n" + "\n".join(lines))


def format_member_list(users) -> str:
    """Список участников со статусом активации (кто перешёл по ссылке)."""
    if not users:
        return "Участников нет. Добавьте: /addmember или /addteam"
    lines = []
    for i, u in enumerate(users, 1):
        uname = f"@{u['username']}" if u["username"] else "—"
        email = u["email"] or "—"
        if u["telegram_id"]:
            status = "✅ активен"
        else:
            status = "⏳ ждёт активации по ссылке"
        lines.append(f"{i}. {u['name']} — {ROLE_LABELS.get(u['role'], u['role'])}\n"
                     f"  {uname} · {email} · {status}")
    active = sum(1 for u in users if u["telegram_id"])
    return (f"👥 Участники: {len(users)} "
            f"(активировано {active}, ждут {len(users) - active})\n\n"
            + "\n".join(lines))


async def team_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """PM: список участников со статусом активации + удаление приглашённых."""
    user = current_user(update, context)
    if not is_pm(user, update.effective_user.id):
        await update.message.reply_text("Список участников доступен PM.")
        return
    users = repo(context).list_users()
    await update.message.reply_text(
        format_member_list(users),
        reply_markup=_team_keyboard(users))


def _team_keyboard(users) -> InlineKeyboardMarkup | None:
    """Кнопки 🗑 для участников, ещё не активировавших аккаунт."""
    pending = [u for u in users if not u["telegram_id"]]
    if not pending:
        return None
    rows = [[InlineKeyboardButton(f"🗑 {u['name']}",
                                  callback_data=f"del_member:{u['id']}")]
            for u in pending]
    return InlineKeyboardMarkup(rows)


async def member_del(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Удаление приглашённого участника: del_member:<id> — подтверждение,
    del_member_yes:<id> — удалить, del_member_no — отмена."""
    query = update.callback_query
    await query.answer()
    user = current_user(update, context)
    if not is_pm(user, update.effective_user.id):
        await query.edit_message_text("Удалять участников может только PM.")
        return
    r = repo(context)
    parts = query.data.split(":")
    action = parts[0]

    if action == "del_member_no":
        await query.edit_message_text("Отменено — участник сохранён.")
        return

    target_id = int(parts[1])
    target = r.get_user(target_id)
    if not target:
        await query.edit_message_text("Участник не найден (уже удалён?).")
        return

    if action == "del_member":
        if target["telegram_id"]:
            await query.edit_message_text(
                f"⚠️ {target['name']} уже активировал аккаунт — "
                f"удаление активных участников не поддерживается.")
            return
        uname = f" (@{target['username']})" if target["username"] else ""
        await query.edit_message_text(
            f"Удалить участника {target['name']}{uname}?\n"
            f"Ссылка-приглашение станет недействительной.",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("✅ Удалить",
                                     callback_data=f"del_member_yes:{target_id}"),
                InlineKeyboardButton("❌ Отмена", callback_data="del_member_no"),
            ]]))
        return

    # del_member_yes — финальные проверки перед удалением
    if target["telegram_id"]:
        await query.edit_message_text(
            f"⚠️ {target['name']} уже активировал аккаунт — не удаляю.")
        return
    tasks = r.list_tasks(assignee_id=target_id)
    if tasks:
        codes = ", ".join(t["code"] for t in tasks[:10])
        await query.edit_message_text(
            f"⚠️ У {target['name']} есть задачи: {codes}.\n"
            f"Сначала отмените или переназначьте их, затем удалите участника.")
        return
    removed = r.delete_invited_user(target_id, author_id=user["id"] if user else None)
    if removed:
        await query.edit_message_text(
            f"🗑 Участник {removed['name']} удалён, приглашение отозвано.")
    else:
        await query.edit_message_text("Не удалось удалить участника.")


async def mytasks(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = current_user(update, context)
    if not user:
        await update.message.reply_text("Сначала зарегистрируйтесь: /start")
        return
    tasks = repo(context).list_tasks(assignee_id=user["id"],
                                     statuses=ACTIVE_STATUSES)
    await update.message.reply_text(
        "📋 Ваши активные задачи:\n\n" + format_task_list(tasks, repo(context)))


async def tasks_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = current_user(update, context)
    if not can_read_reports(user, update.effective_user.id):
        await update.message.reply_text("Команда доступна PM и супервайзеру.")
        return
    r = repo(context)
    tasks = r.list_tasks(statuses=ACTIVE_STATUSES)
    await update.message.reply_text(
        "📋 Активные задачи портфеля:\n\n" + format_task_list(tasks, r))


async def projects_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = current_user(update, context)
    if not can_read_reports(user, update.effective_user.id):
        await update.message.reply_text("Команда доступна PM и супервайзеру.")
        return
    r = repo(context)
    markup = None
    if is_pm(user, update.effective_user.id):
        rows = [[InlineKeyboardButton(f"📦 {p['code']}",
                                      callback_data=f"proj_arch:{p['id']}"),
                 InlineKeyboardButton(f"🗑 {p['code']}",
                                      callback_data=f"proj_del:{p['id']}")]
                for p in r.list_projects()]
        if rows:
            markup = InlineKeyboardMarkup(rows)
    await update.message.reply_text(format_project_list(r), reply_markup=markup)


def _archive_confirm(project) -> tuple[str, InlineKeyboardMarkup]:
    text = (f"📦 Архивировать проект {project_label(project)}?\n"
            f"Задачи и история сохранятся; проект скроется из списков, "
            f"напоминаний и отчётов.\n"
            f"Вернуть можно в любой момент: «восстанови проект "
            f"{project['code']}»")
    kb = [[InlineKeyboardButton("✅ Архивировать",
                                callback_data=f"proj_arch_yes:{project['id']}"),
           InlineKeyboardButton("❌ Отмена", callback_data="proj_no")]]
    return text, InlineKeyboardMarkup(kb)


def _delete_confirm(r: Repository, project) -> tuple[str, InlineKeyboardMarkup]:
    tasks = r.list_tasks(project_id=project["id"], include_archived=True)
    n_active = sum(1 for t in tasks if t["status"] in ACTIVE_STATUSES)
    text = (f"🗑 Удалить проект {project_label(project)}?\n"
            f"Безвозвратно удалятся: задач — {len(tasks)} "
            f"(активных {n_active}), история статусов и напоминаний.\n"
            f"Если проект завершён или нужен для истории — лучше в архив.")
    kb = [[InlineKeyboardButton("✅ Удалить навсегда",
                                callback_data=f"proj_del_yes:{project['id']}")],
          [InlineKeyboardButton("📦 Лучше в архив",
                                callback_data=f"proj_arch:{project['id']}"),
           InlineKeyboardButton("❌ Отмена", callback_data="proj_no")]]
    return text, InlineKeyboardMarkup(kb)


async def project_admin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Архивация/удаление проектов: proj_arch / proj_del — подтверждение,
    proj_arch_yes / proj_del_yes — выполнение, proj_no — отмена."""
    query = update.callback_query
    await query.answer()
    user = current_user(update, context)
    if not is_pm(user, update.effective_user.id):
        await query.edit_message_text("Управлять проектами может только PM.")
        return
    r = repo(context)
    parts = query.data.split(":")
    action = parts[0]

    if action == "proj_no":
        await query.edit_message_text("Отменено — проект не изменён.")
        return

    project = r.get_project(int(parts[1]))
    if not project:
        await query.edit_message_text("Проект не найден (уже удалён?).")
        return

    if action == "proj_arch":
        text, markup = _archive_confirm(project)
        await query.edit_message_text(text, reply_markup=markup)
        return
    if action == "proj_del":
        text, markup = _delete_confirm(r, project)
        await query.edit_message_text(text, reply_markup=markup)
        return

    if action == "proj_arch_yes":
        r.archive_project(project["id"], user["id"] if user else None)
        await query.edit_message_text(
            f"📦 Проект {project_label(project)} в архиве.\n"
            f"Восстановить: «восстанови проект {project['code']}»")
        return

    # proj_del_yes — каскадное удаление
    tasks = r.list_tasks(project_id=project["id"], include_archived=True)
    calendar = CalendarSync(r)
    for t in tasks:  # снять события календаря, если синк настроен
        if t["calendar_event_id"]:
            try:
                calendar.delete_task_event(t, project)
            except Exception:
                pass
    result = r.delete_project(project["id"], user["id"] if user else None)
    if result:
        await query.edit_message_text(
            f"🗑 Проект {result['code']} «{result['name']}» удалён "
            f"(задач: {result['tasks']}). Действие записано в журнал.")
    else:
        await query.edit_message_text("Не удалось удалить проект.")


# ---------------------------------------------------------------- статусы

async def done_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = current_user(update, context)
    if not user:
        await update.message.reply_text("Сначала зарегистрируйтесь: /start")
        return
    if not context.args or not TASK_CODE.match(context.args[0]):
        await update.message.reply_text("Формат: /done TASK-NNN")
        return
    r = repo(context)
    task = r.get_task_by_code(context.args[0])
    if not task:
        await update.message.reply_text("Задача не найдена.")
        return
    r.set_status(task["id"], "on_review", user["id"],
                 comment="Исполнитель отметил готовность")
    await update.message.reply_text(
        f"✅ {task['code']} переведена в статус «На проверке». PM уведомлён.")
    await notify_pms(context.application,
                     f"🔍 На проверку: {task_line(task, r, date.today())}")


async def status_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """FR: /status TASK-NNN [текст] — обновление статуса исполнителем."""
    user = current_user(update, context)
    if not user:
        await update.message.reply_text("Сначала зарегистрируйтесь: /start")
        return ConversationHandler.END
    if not context.args or not TASK_CODE.match(context.args[0]):
        await update.message.reply_text("Формат: /status TASK-NNN [комментарий]")
        return ConversationHandler.END
    r = repo(context)
    task = r.get_task_by_code(context.args[0])
    if not task:
        await update.message.reply_text("Задача не найдена.")
        return ConversationHandler.END
    context.user_data["st_task_id"] = task["id"]
    if len(context.args) > 1:
        return await _apply_status_text(update, context, " ".join(context.args[1:]))
    await update.message.reply_text(
        f"{task['code']} — {task['title']}\n"
        f"Напишите статус свободным текстом (например: «в работе, готово на 70%, "
        f"жду ответа от безопасности») или /cancel:")
    return ST_TEXT


async def status_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    return await _apply_status_text(update, context, update.message.text.strip())


async def _apply_status_text(update: Update, context: ContextTypes.DEFAULT_TYPE,
                             text: str) -> int:
    r = repo(context)
    user = current_user(update, context)
    task = r.get_task(context.user_data["st_task_id"])
    llm = LLMModule(r)
    parsed = llm.parse_status_reply(text)

    status = parsed["status"]
    if status == "unclear":
        # FR-13/FR-29: не распознано — сохраняем комментарий. Но содержательный
        # апдейт по новой задаче означает начало работы: new -> in_progress.
        status = "in_progress" if task["status"] == "new" else task["status"]
        r.set_status(task["id"], status, user["id"],
                     comment=parsed["comment"], progress=parsed["progress"])
        bump = ("\nСтатус переведён: Новая → В работе."
                if status == "in_progress" and task["status"] == "new" else "")
        await update.message.reply_text(
            "Комментарий сохранён, но статус распознать не удалось — "
            "передал PM на разбор. Чтобы обновить точно, используйте кнопки "
            "в запросе статуса или формулировки: «в работе», «готово», "
            "«заблокирована»." + bump)
        await notify_pms(context.application,
                         f"❓ Неоднозначный статус по {task['code']} от {user['name']}:\n"
                         f"«{text}»")
        return ConversationHandler.END

    if status == "done" and not is_pm(user, update.effective_user.id):
        status = "on_review"  # исполнитель не закрывает задачу сам; PM — может
    r.set_status(task["id"], status, user["id"],
                 comment=parsed["comment"], progress=parsed["progress"])
    label = STATUS_LABELS[status]
    extra = f", {parsed['progress']}%" if parsed["progress"] is not None else ""
    await update.message.reply_text(
        f"✅ {task['code']}: статус «{label}»{extra} сохранён.")
    if status in ("on_review", "blocked"):
        await notify_pms(context.application,
                         f"{'🔍' if status == 'on_review' else '⛔'} {task['code']} — "
                         f"{label} ({user['name']}): {parsed['comment']}")
    return ConversationHandler.END


# ------------------------------------------------- перенос срока (FR-06)

async def _request_extension(update: Update, context: ContextTypes.DEFAULT_TYPE,
                             user, task, new_deadline: date, reason: str) -> None:
    """Запрос переноса срока к PM (общий для /extend и свободного текста)."""
    r = repo(context)
    r.set_extension_pending(task["id"], True)
    r.audit("extension_requested", user["id"],
            f"{task['code']} -> {new_deadline.isoformat()} ({reason})")
    await update.message.reply_text(
        f"Запрос на перенос {task['code']} на {fmt_date(new_deadline.isoformat())} "
        f"отправлен PM.")
    keyboard = [[
        InlineKeyboardButton("✅ Одобрить",
                             callback_data=f"ext:yes:{task['id']}:{new_deadline.isoformat()}"),
        InlineKeyboardButton("❌ Отклонить", callback_data=f"ext:no:{task['id']}:"),
    ]]
    await notify_pms(
        context.application,
        f"📨 Запрос переноса срока от {user['name']}:\n"
        f"{task_line(task, r, date.today())}\n"
        f"Новый срок: {fmt_date(new_deadline.isoformat())}\nПричина: {reason}",
        reply_markup=InlineKeyboardMarkup(keyboard))


async def extend_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Исполнитель: /extend TASK-NNN ДД.ММ.ГГГГ причина — запрос переноса к PM."""
    user = current_user(update, context)
    if not user:
        await update.message.reply_text("Сначала зарегистрируйтесь: /start")
        return
    if len(context.args) < 2 or not TASK_CODE.match(context.args[0]):
        await update.message.reply_text(
            "Формат: /extend TASK-NNN ДД.ММ.ГГГГ причина")
        return
    r = repo(context)
    task = r.get_task_by_code(context.args[0])
    new_deadline = parse_deadline(context.args[1])
    if not task or not new_deadline:
        await update.message.reply_text("Проверьте код задачи и дату (ДД.ММ.ГГГГ).")
        return
    reason = " ".join(context.args[2:]) or "без указания причины"
    await _request_extension(update, context, user, task, new_deadline, reason)


async def _pm_reschedule(update: Update, context: ContextTypes.DEFAULT_TYPE,
                         pm, task, new_deadline: date) -> None:
    """PM напрямую переносит срок задачи (без запроса исполнителя):
    дедлайн + календарь + уведомление исполнителя."""
    r = repo(context)
    r.set_deadline(task["id"], new_deadline, pm["id"])
    # FR-22: обновить событие в календаре
    calendar = CalendarSync(r)
    project = r.get_project(task["project_id"])
    assignee = r.get_user(task["assignee_id"])
    updated_task = r.get_task(task["id"])
    uid = calendar.upsert_task_event(updated_task, assignee["name"], project)
    if uid:
        r.set_calendar_event(task["id"], uid)
    await update.message.reply_text(
        f"✅ Срок перенесён: {task['code']} «{task['title']}» → "
        f"{fmt_date(new_deadline.isoformat())}")
    if assignee["telegram_id"]:
        try:
            await context.application.bot.send_message(
                assignee["telegram_id"],
                f"📅 Срок по {task['code']} изменён PM: новый дедлайн "
                f"{fmt_date(new_deadline.isoformat())}.")
        except Exception:
            pass


async def extend_decision(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    _, decision, task_id, new_deadline = query.data.split(":", 3)
    r = repo(context)
    pm = current_user(update, context)
    if not is_pm(pm, update.effective_user.id):
        await query.edit_message_text("Решение по переносу принимает PM.")
        return
    task = r.get_task(int(task_id))
    assignee = r.get_user(task["assignee_id"])
    if decision == "yes":
        r.set_deadline(task["id"], date.fromisoformat(new_deadline), pm["id"])
        # FR-22: обновить событие в календаре
        calendar = CalendarSync(r)
        project = r.get_project(task["project_id"])
        updated_task = r.get_task(task["id"])
        uid = calendar.upsert_task_event(updated_task, assignee["name"], project)
        if uid:
            r.set_calendar_event(task["id"], uid)
        await query.edit_message_text(
            f"✅ Перенос одобрен: {task['code']} → {fmt_date(new_deadline)}")
        notice = f"✅ Перенос одобрен: {task['code']} — новый срок {fmt_date(new_deadline)}."
    else:
        r.set_extension_pending(task["id"], False)
        r.audit("extension_rejected", pm["id"], task["code"])
        await query.edit_message_text(f"❌ Перенос {task['code']} отклонён.")
        notice = f"❌ Перенос срока по {task['code']} отклонён PM."
    if assignee["telegram_id"]:
        try:
            await context.application.bot.send_message(assignee["telegram_id"], notice)
        except Exception:
            pass


# ------------------------------------------------- быстрые кнопки статуса

async def quick_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Кнопки из запросов планировщика: qs:<status>:<task_id>."""
    query = update.callback_query
    await query.answer()
    _, status, task_id = query.data.split(":", 2)
    r = repo(context)
    user = current_user(update, context)
    if not user:
        await query.edit_message_text("Сначала зарегистрируйтесь: /start")
        return
    task = r.get_task(int(task_id))
    if status == "done":
        status = "on_review"
    r.set_status(task["id"], status, user["id"], comment="Быстрый ответ")
    await query.edit_message_text(
        f"✅ {task['code']}: статус «{STATUS_LABELS[status]}» сохранён.")
    if status in ("on_review", "blocked"):
        await notify_pms(context.application,
                         f"{'🔍' if status == 'on_review' else '⛔'} "
                         f"{task_line(task, r, date.today())}")


# ------------------------------------------------- настройки проекта

FREQ_ORDER = ("daily", "twice_weekly", "weekly")


def _settings_text(project) -> str:
    return (f"⚙️ Настройки проекта {project_label(project)}\n\n"
            f"🔍 Проверки исполнения: {FREQUENCY_LABELS[project['check_frequency']]}\n"
            f"📄 Генерация отчётов: {FREQUENCY_LABELS[project['report_frequency']]}\n\n"
            f"Изменить (1 раз/день, 2 раза/нед, 1 раз/нед):")


def _settings_keyboard(project_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(f"🔍 {FREQUENCY_LABELS[f]}",
                              callback_data=f"setf:check:{project_id}:{f}")
         for f in FREQ_ORDER],
        [InlineKeyboardButton(f"📄 {FREQUENCY_LABELS[f]}",
                              callback_data=f"setf:report:{project_id}:{f}")
         for f in FREQ_ORDER],
    ])


async def settings_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """PM: настройка частоты проверок и отчётов по проектам."""
    user = current_user(update, context)
    if not is_pm(user, update.effective_user.id):
        await update.message.reply_text("Команда доступна PM.")
        return
    projects = repo(context).list_projects()
    if not projects:
        await update.message.reply_text(
            "Нет проектов. Создайте: /newproject CODE Название")
        return
    keyboard = [[InlineKeyboardButton(f"{project_label(p)}",
                                      callback_data=f"setp:{p['id']}")]
                for p in projects]
    await update.message.reply_text(
        "⚙️ Выберите проект для настройки расписания:",
        reply_markup=InlineKeyboardMarkup(keyboard))


async def settings_project_cb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    project = repo(context).get_project(int(query.data.split(":")[1]))
    await query.edit_message_text(_settings_text(project),
                                  reply_markup=_settings_keyboard(project["id"]))


async def settings_set_cb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    _, kind, project_id, freq = query.data.split(":")
    r = repo(context)
    pm = current_user(update, context)
    if not is_pm(pm, update.effective_user.id):
        await query.edit_message_text("Настройки меняет PM.")
        return
    r.set_project_frequency(int(project_id),
                            **{("check" if kind == "check" else "report"): freq})
    project = r.get_project(int(project_id))
    await query.edit_message_text(
        "✅ Сохранено.\n\n" + _settings_text(project),
        reply_markup=_settings_keyboard(project["id"]))


# ---------------------------------------------------------------- отчёты

async def digest_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = current_user(update, context)
    if not can_read_reports(user, update.effective_user.id):
        await update.message.reply_text("Дайджест доступен PM и супервайзеру.")
        return
    await update.message.reply_text(
        build_daily_digest(repo(context), date.today(),
                           llm=LLMModule(repo(context))))


async def _send_report(update: Update, context: ContextTypes.DEFAULT_TYPE,
                       user, project=None) -> None:
    """Формирует и отправляет статус-отчёт .docx (весь портфель или проект)."""
    r = repo(context)
    today = date.today()
    week_start = today.fromordinal(today.toordinal() - today.weekday())
    data = build_status_report_data(r, week_start, today,
                                    project_id=project["id"] if project else None)
    from .services import render_status_report_docx, report_facts_text
    llm = LLMModule(r)
    summary = llm.summarize(report_facts_text(data),
                            context="Еженедельный статус-отчёт портфеля проектов")
    suffix = f"_{project['code']}" if project else ""
    path = f"status_report_{today.isoformat()}{suffix}.docx"
    render_status_report_docx(data, path, summary=summary)
    r.audit("report_generated", user["id"], path)
    caption = ("Статус-отчёт за текущую неделю"
               + (f" по проекту {project['code']}" if project else "")
               + " (сформирован автоматически из базы задач).")
    await update.message.reply_document(
        document=open(path, "rb"),
        filename=f"Статус-отчёт{suffix}_{today.isoformat()}.docx",
        caption=caption)


async def report_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """FR-18: статус-отчёт .docx по запросу (текущая неделя).
    Доступен PM и внешнему супервайзеру; /report CODE — по проекту."""
    user = current_user(update, context)
    if not can_read_reports(user, update.effective_user.id):
        await update.message.reply_text("Отчёт доступен PM и супервайзеру.")
        return
    project = None
    if context.args:
        found = find_projects(repo(context), context.args[0])
        if len(found) == 1:
            project = found[0]
        else:
            await update.message.reply_text(
                "Проект не найден или неоднозначен. Формат: /report [CODE]")
            return
    await _send_report(update, context, user, project)


# ------------------------------------------------- свободный текст

STATUS_SHORTCUT = re.compile(
    r"^(?:TASK[-\s]?(\d{1,4})|задач\w*[\s№-]*(\d{1,4}))\s+(.+)$",
    re.IGNORECASE | re.DOTALL)


async def _free_task_draft(update: Update, context: ContextTypes.DEFAULT_TYPE,
                           user, task_fields: dict | None,
                           source_text: str = "") -> None:
    """PM просит задачу свободным текстом: сопоставление с БД,
    уточнение или черновик с кнопками (без ConversationHandler)."""
    parsed = task_fields or {}
    params, question = _nl_resolve(context, parsed, user,
                                   source_text=source_text)
    if question:
        await update.message.reply_text(f"❓ {question}")
        return
    context.user_data.pop("nl_pending", None)
    await _nl_show_confirm(update, context, params, user)


async def free_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Сообщения вне диалогов и команд — управление свободным языком.

    Супервайзер: дайджест / отчёт / задачи по запросу.
    PM: постановка задачи, дайджест, отчёт, списки — через LLM-интенты.
    Исполнитель: «TASK-NNN комментарий» — обновление статуса без /status.
    """
    if update.message is None or not update.message.text:
        return  # служебные апдейты (редактирование, реакции и т.п.)
    user = current_user(update, context)
    if not user:
        await update.message.reply_text("Сначала зарегистрируйтесь: /start")
        return
    text = update.message.text.strip()
    r = repo(context)

    # --- ответ номером пункта из последнего уточняющего списка (все роли) ---
    text, err = _choice_substitute(context, text)
    if err:
        await update.message.reply_text(err)
        return

    # --- исполнитель (и любой пользователь): «TASK-NNN текст» = статус ---
    m = STATUS_SHORTCUT.match(text)
    if m and not is_supervisor(user):
        code = f"TASK-{int(m.group(1) or m.group(2)):03d}"
        task = r.get_task_by_code(code)
        if task:
            context.user_data["st_task_id"] = task["id"]
            await _apply_status_text(update, context, m.group(3).strip())
            return

    # --- супервайзер: только чтение ---
    if is_supervisor(user):
        llm = LLMModule(r)
        intent = llm.parse_supervisor_intent(text, projects=r.list_projects())
        if intent is None:
            await update.message.reply_text(
                "LLM не подключена, поэтому доступны команды:\n"
                "/digest — дайджест дня\n/report [CODE] — статус-отчёт .docx\n"
                "/tasks — активные задачи")
            return
        action = intent["action"]
        project = None
        if intent["project"]:
            found = find_projects(r, intent["project"])
            if len(found) == 1:
                project = found[0]
            elif len(found) > 1 and action in ("report", "tasks"):
                _save_choices(context, [p["code"] for p in found], text)
                listing = "\n".join(f"{i}. {project_label(p)}"
                                    for i, p in enumerate(found, 1))
                await update.message.reply_text(
                    f"Подходит несколько проектов, уточните:\n{listing}\n"
                    f"Можно ответить номером.")
                return
        if action == "digest":
            await update.message.reply_text(
                build_daily_digest(r, date.today(), llm=llm))
        elif action == "report":
            await _send_report(update, context, user, project)
        elif action == "tasks":
            tasks = r.list_tasks(project_id=project["id"] if project else None,
                                 statuses=ACTIVE_STATUSES)
            scope = f"проекта {project['code']}" if project else "портфеля"
            await update.message.reply_text(
                f"📋 Активные задачи {scope}:\n\n" + format_task_list(tasks, r))
        elif action == "projects":
            await update.message.reply_text(format_project_list(r))
        else:
            await update.message.reply_text(
                "Не понял запрос. Я могу прислать:\n"
                "· дайджест дня — например «что нового сегодня?»\n"
                "· статус-отчёт .docx — «пришли отчёт по MBANK»\n"
                "· список активных задач — «какие задачи в работе?»")
        return

    # --- PM: маршрутизация намерений ---
    if is_pm(user, update.effective_user.id):
        if not Settings.llm_enabled():
            await update.message.reply_text(
                "Свободный текст требует подключённой LLM. "
                "Пока — команды: /task, /digest, /report, /tasks, /help")
            return
        pending = context.user_data.get("nl_pending")
        full_text = f"{pending}. {text}" if pending else text
        llm = LLMModule(r)
        users = [u for u in r.list_users()
                 if u["role"] in ("executor", "pm", "admin")]
        intent = llm.parse_pm_intent(
            full_text, today=date.today(), projects=r.list_projects(),
            users=users, author_name=user["name"])
        if intent is None:
            await update.message.reply_text(
                "Не смог разобрать сообщение. Попробуйте иначе "
                "или используйте команды: /help")
            return
        action = intent["action"]
        if action == "create_task":
            context.user_data["nl_pending"] = full_text
            await _free_task_draft(update, context, user, intent["task"],
                                   source_text=full_text)
            return
        context.user_data.pop("nl_pending", None)
        if action == "add_member":
            member = intent["member"] or {}
            name = member.get("name")
            if not name:
                await update.message.reply_text(
                    "Кого зарегистрировать? Напишите, например:\n"
                    "«добавь исполнителя Иван Петров, @ipetrov, "
                    "i.petrov@bank.ru»")
                return
            role = member.get("role") or "executor"
            if member.get("username") and r.get_user_by_username(
                    member["username"]):
                await update.message.reply_text(
                    f"⚠️ @{member['username']} уже зарегистрирован.")
                return
            if member.get("email") and r.get_user_by_email(member["email"]):
                await update.message.reply_text(
                    f"⚠️ {member['email']} уже зарегистрирован.")
                return
            new_user = r.create_invited_user(
                name=name, role=role, author_id=user["id"],
                username=member.get("username"), email=member.get("email"))
            bot_username = (await context.application.bot.get_me()).username
            link = (f"https://t.me/{bot_username}"
                    f"?start=inv_{new_user['invite_token']}")
            await update.message.reply_text(
                f"✅ Участник добавлен: {new_user['name']} "
                f"({ROLE_LABELS[new_user['role']]}).\n\n"
                f"Отправьте ему ссылку-приглашение — аккаунт привяжется "
                f"автоматически:\n{link}")
        elif action == "remove_member":
            member = intent["member"] or {}
            found = []
            if member.get("username"):
                u = r.get_user_by_username(member["username"])
                found = [u] if u else []
            if not found and member.get("name"):
                q = member["name"].lower()
                found = [u for u in r.list_users() if q in u["name"].lower()]
            if not found:
                await update.message.reply_text(
                    "Не нашёл такого участника. "
                    "Список с кнопками удаления: /team")
                return
            if len(found) > 1:
                _save_choices(context, [u["name"] for u in found], full_text)
                names = "\n".join(f"{i}. {u['name']} "
                                  f"(@{u['username'] or '—'})"
                                  for i, u in enumerate(found, 1))
                await update.message.reply_text(
                    f"Нашлось несколько участников:\n{names}\n\n"
                    f"Уточните @username или удалите кнопкой: /team")
                return
            target = found[0]
            if target["telegram_id"]:
                await update.message.reply_text(
                    f"⚠️ {target['name']} уже активировал аккаунт — "
                    f"удаление активных участников не поддерживается. "
                    f"Могу удалить только ожидающих приглашения.")
                return
            uname = f" (@{target['username']})" if target["username"] else ""
            await update.message.reply_text(
                f"Удалить участника {target['name']}{uname}?\n"
                f"Ссылка-приглашение станет недействительной.",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton(
                        "✅ Удалить",
                        callback_data=f"del_member_yes:{target['id']}"),
                    InlineKeyboardButton("❌ Отмена",
                                         callback_data="del_member_no"),
                ]]))
        elif action == "members":
            await update.message.reply_text(
                format_member_list(r.list_users()))
        elif action == "projects":
            await update.message.reply_text(format_project_list(r))
        elif action == "reschedule":
            res = intent["reschedule"] or {}
            code = res.get("task_code") or extract_task_code(text)
            task = r.get_task_by_code(code) if code else None
            if not task:
                await update.message.reply_text(
                    "По какой задаче перенос? Укажите код, например: "
                    "«перенеси TASK-001 на пятницу».\n"
                    "Активные задачи: /tasks")
                return
            new_deadline = date_hint(full_text, date.today())
            if new_deadline is None and res.get("deadline"):
                try:
                    new_deadline = date.fromisoformat(res["deadline"])
                except ValueError:
                    new_deadline = parse_deadline(res["deadline"])
            if not new_deadline:
                await update.message.reply_text(
                    f"На какую дату перенести {task['code']}? "
                    f"Например: «перенеси {task['code']} на пятницу» "
                    f"или «… на 10.12.2026»")
                return
            await _pm_reschedule(update, context, user, task, new_deadline)
        elif action in ("archive_project", "delete_project"):
            q = intent["project"]
            found = find_projects(r, q) if q else []
            if not found:
                await update.message.reply_text(
                    "Какой проект? Список с кнопками архива/удаления: "
                    "/projects")
                return
            if len(found) > 1:
                _save_choices(context, [p["code"] for p in found], full_text)
                listing = "\n".join(f"{i}. {project_label(p)}"
                                    for i, p in enumerate(found, 1))
                await update.message.reply_text(
                    f"Подходит несколько проектов, уточните:\n{listing}\n"
                    f"Можно ответить номером.")
                return
            if action == "archive_project":
                text, markup = _archive_confirm(found[0])
            else:
                text, markup = _delete_confirm(r, found[0])
            await update.message.reply_text(text, reply_markup=markup)
        elif action == "restore_project":
            q = (intent["project"] or "").lower()
            archived = r.list_archived_projects()
            found = [p for p in archived
                     if q and (q in p["code"].lower() or q in p["name"].lower())]
            if not archived:
                await update.message.reply_text("Архив проектов пуст.")
            elif not found:
                listing = "\n".join(f"{i}. {project_label(p)}"
                                    for i, p in enumerate(archived, 1))
                await update.message.reply_text(
                    f"Не нашёл такой проект в архиве. В архиве:\n{listing}")
            elif len(found) > 1:
                _save_choices(context, [p["code"] for p in found], full_text)
                listing = "\n".join(f"{i}. {project_label(p)}"
                                    for i, p in enumerate(found, 1))
                await update.message.reply_text(
                    f"Подходит несколько проектов, уточните:\n{listing}\n"
                    f"Можно ответить номером.")
            else:
                r.unarchive_project(found[0]["id"], user["id"])
                await update.message.reply_text(
                    f"✅ Проект {found[0]['code']} «{found[0]['name']}» "
                    f"восстановлен из архива.")
        elif action == "rename_project":
            q = intent["project"]
            found = find_projects(r, q) if q else []
            if not found:
                await update.message.reply_text(
                    "Какой проект переименовать? Например: «переименуй "
                    "проект MIR в Эмиссия и выпуск карт МИР»")
                return
            if len(found) > 1:
                _save_choices(context, [p["code"] for p in found], full_text)
                listing = "\n".join(f"{i}. {project_label(p)}"
                            for i, p in enumerate(found, 1))
                await update.message.reply_text(
                    f"Подходит несколько проектов, уточните:\n{listing}\n"
                    f"Можно ответить номером.")
                return
            new_name = intent.get("rename_name")
            if not new_name:
                await update.message.reply_text(
                    f"На какое название переименовать "
                    f"{project_label(found[0])}? Например: «переименуй "
                    f"{found[0]['code']} в …»")
                return
            old_label = project_label(found[0])
            renamed = r.rename_project(found[0]["id"], new_name, user["id"])
            await update.message.reply_text(
                f"✅ Проект переименован.\nБыло: {old_label}\n"
                f"Стало: {project_label(renamed)}")
        elif action == "comment_task":
            ct = intent["comment_task"] or {}
            code = ct.get("task_code") or extract_task_code(text)
            task = r.get_task_by_code(code) if code else None
            if not task:
                await update.message.reply_text(
                    "По какой задаче заметка? Укажите код, например: "
                    "«заметка по TASK-001: доступы получены»")
                return
            # Текст заметки — дословно из исходного сообщения после кода задачи
            comment = ""
            m_code = TASK_CODE_TEXT_RE.search(text)
            if m_code:
                comment = re.sub(r"^[\s\-–—:,.«»\"'']+", "",
                                 text[m_code.end():]).strip()
                comment = comment.rstrip('\"').rstrip('"').strip()
            if not comment:
                await update.message.reply_text(
                    f"Какой текст заметки для {task['code']}? "
                    f"Например: «заметка по {task['code']}: доступы получены»")
                return
            was_new = task["status"] == "new"
            r.add_comment(task["id"], user["id"], comment)
            auto = ("\nСтатус переведён: Новая → В работе."
                    if was_new else "")
            await update.message.reply_text(
                f"📝 Заметка добавлена к {task['code']} «{task['title']}»:\n"
                f"«{comment}»{auto}")
        elif action == "set_status":
            ss = intent["set_status"] or {}
            code = ss.get("task_code") or extract_task_code(text)
            task = r.get_task_by_code(code) if code else None
            if not task:
                await update.message.reply_text(
                    "По какой задаче меняем статус? Например: "
                    "«задача 6 выполнена» или «отметь TASK-003 в работе».\n"
                    "Активные задачи: /tasks")
                return
            status_text = ss.get("status_text")
            if not status_text:
                # формулировка — дословно из сообщения после кода задачи
                m_code = TASK_CODE_TEXT_RE.search(text)
                if m_code:
                    status_text = re.sub(r"^[\s\-–—:,.]+", "",
                                         text[m_code.end():]).strip()
            if not status_text:
                await update.message.reply_text(
                    f"Какой статус поставить {task['code']}? Например: "
                    "«задача 6 в работе», «задача 6 выполнена», "
                    "«задача 6 заблокирована».")
                return
            context.user_data["st_task_id"] = task["id"]
            await _apply_status_text(update, context, status_text)
        elif action == "new_project":
            pn = intent["project_new"] or {}
            name, code = pn.get("name"), pn.get("code")
            if not name:
                await update.message.reply_text(
                    "Как назовём проект? Например: «создай проект KREDIT "
                    "Кредитный конвейер» (код латиницей)")
            elif not code:
                await update.message.reply_text(
                    f"Уточните код проекта латиницей, например: «создай "
                    f"проект KREDIT {name}»")
            else:
                try:
                    project = r.create_project(code, name)
                    await update.message.reply_text(
                        f"✅ Проект создан: {project['code']} — "
                        f"{project['name']}\nНастройки частоты: /settings")
                except Exception:
                    await update.message.reply_text(
                        f"Проект с кодом {code} уже существует.")
        elif action == "settings":
            st = intent["settings"] or {}
            found = find_projects(r, st["project"]) if st.get("project") else []
            if len(found) == 1 and st.get("frequency") and st.get("kind"):
                kw = {st["kind"]: st["frequency"]}
                r.set_project_frequency(found[0]["id"], **kw)
                await update.message.reply_text(
                    "✅ Сохранено.\n\n" + _settings_text(found[0]),
                    reply_markup=_settings_keyboard(found[0]["id"]))
            elif len(found) == 1:
                await update.message.reply_text(
                    _settings_text(found[0]),
                    reply_markup=_settings_keyboard(found[0]["id"]))
            else:
                keyboard = [[InlineKeyboardButton(
                    f"{project_label(p)}",
                    callback_data=f"setp:{p['id']}")]
                    for p in r.list_projects()]
                if keyboard:
                    await update.message.reply_text(
                        "Для какого проекта настроить частоту?",
                        reply_markup=InlineKeyboardMarkup(keyboard))
                else:
                    await update.message.reply_text(
                        "Нет проектов. Создайте: «создай проект CODE "
                        "Название»")
        elif action == "digest":
            await update.message.reply_text(
                build_daily_digest(r, date.today(), llm=llm))
        elif action == "report":
            project = None
            if intent["project"]:
                found = find_projects(r, intent["project"])
                if len(found) == 1:
                    project = found[0]
            await _send_report(update, context, user, project)
        elif action == "tasks":
            project = None
            if intent["project"]:
                found = find_projects(r, intent["project"])
                if len(found) == 1:
                    project = found[0]
            tasks = r.list_tasks(project_id=project["id"] if project else None,
                                 statuses=ACTIVE_STATUSES)
            scope = f"проекта {project['code']}" if project else "портфеля"
            await update.message.reply_text(
                f"📋 Активные задачи {scope}:\n\n" + format_task_list(tasks, r))
        elif action == "mytasks":
            tasks = r.list_tasks(assignee_id=user["id"],
                                 statuses=ACTIVE_STATUSES)
            await update.message.reply_text(
                "📋 Ваши активные задачи:\n\n" + format_task_list(tasks, r))
        else:
            await update.message.reply_text(
                "Не понял запрос. Я умею:\n"
                "· поставить задачу — «Марии подготовить контур к пятнице, "
                "срочно» или «себе: созвон завтра»\n"
                "· создать проект — «создай проект KREDIT Кредитный "
                "конвейер»\n"
                "· настроить частоту — «отчёты по MBANK раз в неделю»\n"
                "· зарегистрировать участника — «добавь исполнителя "
                "Иван Петров, @ipetrov»\n"
                "· показать команду — «список исполнителей»\n"
                "· показать дайджест — «что нового сегодня?»\n"
                "· прислать отчёт — «отчёт по MBANK»\n"
                "· список задач — «что в работе?»\n"
                "· список проектов — «какие проекты?»\n"
                "· перенести срок — «перенеси TASK-001 на пятницу»\n"
                "· заметка по задаче — «заметка по TASK-001: доступы получены»\n"
                "Команды: /help")
        return

    # --- исполнитель: LLM-интенты ---
    if Settings.llm_enabled():
        llm = LLMModule(r)
        my_tasks = r.list_tasks(assignee_id=user["id"],
                                statuses=ACTIVE_STATUSES)
        intent = llm.parse_executor_intent(text, today=date.today(),
                                           tasks=my_tasks)
        if intent is not None:
            if intent["action"] == "mytasks":
                await update.message.reply_text(
                    "📋 Ваши активные задачи:\n\n"
                    + format_task_list(my_tasks, r))
                return
            if intent["action"] == "extend":
                task = (r.get_task_by_code(intent["task_code"])
                        if intent["task_code"] else None)
                deadline = date_hint(text, date.today())
                if deadline is None and intent["deadline"]:
                    try:
                        deadline = date.fromisoformat(intent["deadline"])
                    except ValueError:
                        deadline = parse_deadline(intent["deadline"])
                if task and deadline:
                    await _request_extension(
                        update, context, user, task, deadline,
                        intent["reason"] or "без указания причины")
                elif task:
                    await update.message.reply_text(
                        f"На какую дату перенести {task['code']}? "
                        f"Например: «перенеси {task['code']} на 05.12.2026»")
                else:
                    if my_tasks:
                        _save_choices(context,
                                      [t["code"] for t in my_tasks], text)
                        listing = "\n".join(
                            f"{i}. {t['code']} — {t['title']}"
                            for i, t in enumerate(my_tasks, 1))
                        await update.message.reply_text(
                            "По какой задаче перенос?\n" + listing
                            + "\nМожно ответить номером.")
                    else:
                        await update.message.reply_text(
                            "По какой задаче перенос? Укажите код, например: "
                            "«перенеси TASK-001 на пятницу, жду доступы».\n"
                            "Ваши задачи: /mytasks")
                return
    await update.message.reply_text(
        "Я понимаю:\n"
        "· статус задачи — «TASK-001 всё готово, жду проверки» или "
        "«задача 10 в работе, 50%»\n"
        "· перенос срока — «перенеси TASK-001 на пятницу, жду доступы»\n"
        "· мои задачи — «что мне делать?»\n"
        "На уточняющий список можно ответить номером пункта («2»).\n"
        "Команды: /status, /extend, /mytasks, /help")


# ---------------------------------------------------------------- прочее

async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "Команды:\n"
        "/start — регистрация\n"
        "/mytasks — мои активные задачи\n"
        "/status TASK-NNN [текст] — обновить статус\n"
        "/done TASK-NNN — отметить готовность (на проверку PM)\n"
        "/extend TASK-NNN ДД.ММ.ГГГГ причина — запросить перенос срока\n"
        "\nДля PM:\n"
        "/newproject CODE Название — создать проект\n"
        "/addmember — добавить участника (ссылка-приглашение)\n"
        "/addteam — добавить команду списком\n"
        "/team — участники и статус активации (🗑 — удалить приглашённого)\n"
        "/newtask — мастер постановки задачи (можно себе — кнопка «👤 Себе»)\n"
        "/task <текст> — задача свободным языком (разбирает LLM)\n"
        "/tasks — активные задачи портфеля\n"
        "/projects — активные проекты (📦 архив / 🗑 удаление)\n"
        "«переименуй проект CODE в …» — сменить название проекта\n"
        "/settings — частота проверок и отчётов по проектам\n"
        "/digest — дайджест немедленно\n"
        "/report [CODE] — статус-отчёт .docx за неделю\n"
        "\nДля супервайзера (только чтение):\n"
        "/digest, /report [CODE], /tasks, /projects — или просто напишите запрос "
        "своими словами, например «пришли отчёт по MBANK»\n"
        "\n💬 Можно без команд: PM — «поставь задачу Марии ... к пятнице», "
        "«что нового?», «отчёт по MBANK»; исполнитель — «TASK-001 всё "
        "готово» (обновление статуса текстом). «Задача 10» = TASK-010. "
        "На уточняющий список можно ответить номером пункта («2»)")


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.pop("nl_pending", None)
    context.user_data.pop("nl_choices", None)
    await update.message.reply_text("Отменено.")
    return ConversationHandler.END


def register_handlers(app: Application) -> None:
    reg_conv = ConversationHandler(
        entry_points=[CommandHandler("start", start)],
        states={
            REG_NAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, reg_name)],
            REG_EMAIL: [MessageHandler(filters.TEXT & ~filters.COMMAND, reg_email)],
            REG_ROLE: [CallbackQueryHandler(reg_role, pattern=r"^reg_role:")],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
    )
    newtask_conv = ConversationHandler(
        entry_points=[CommandHandler("newtask", newtask_start)],
        states={
            NT_PROJECT: [CallbackQueryHandler(nt_project, pattern=r"^nt_project:")],
            NT_TITLE: [MessageHandler(filters.TEXT & ~filters.COMMAND, nt_title)],
            NT_DESC: [MessageHandler(filters.TEXT & ~filters.COMMAND, nt_desc)],
            NT_ASSIGNEE: [CallbackQueryHandler(nt_assignee, pattern=r"^nt_assignee:")],
            NT_DEADLINE: [MessageHandler(filters.TEXT & ~filters.COMMAND, nt_deadline)],
            NT_PRIORITY: [CallbackQueryHandler(nt_priority, pattern=r"^nt_prio:")],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
    )
    status_conv = ConversationHandler(
        entry_points=[CommandHandler("status", status_start)],
        states={
            ST_TEXT: [MessageHandler(filters.TEXT & ~filters.COMMAND, status_text)],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
    )
    addmember_conv = ConversationHandler(
        entry_points=[CommandHandler("addmember", addmember_start)],
        states={
            AM_NAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, am_name)],
            AM_USERNAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, am_username)],
            AM_EMAIL: [MessageHandler(filters.TEXT & ~filters.COMMAND, am_email)],
            AM_ROLE: [CallbackQueryHandler(am_role, pattern=r"^am_role:")],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
    )
    addteam_conv = ConversationHandler(
        entry_points=[CommandHandler("addteam", addteam_start)],
        states={
            AT_LIST: [MessageHandler(filters.TEXT & ~filters.COMMAND, at_list)],
            AT_ROLE: [CallbackQueryHandler(at_role, pattern=r"^at_role:")],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
    )
    task_nl_conv = ConversationHandler(
        entry_points=[CommandHandler("task", task_nl_start)],
        states={
            NL_CLARIFY: [MessageHandler(filters.TEXT & ~filters.COMMAND,
                                        nl_clarify)],
            NL_CONFIRM: [CallbackQueryHandler(nl_confirm,
                                              pattern=r"^nl_confirm:")],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
    )
    app.add_handler(reg_conv)
    app.add_handler(newtask_conv)
    app.add_handler(status_conv)
    app.add_handler(addmember_conv)
    app.add_handler(addteam_conv)
    app.add_handler(task_nl_conv)
    app.add_handler(CommandHandler("newproject", newproject))
    app.add_handler(CommandHandler("mytasks", mytasks))
    app.add_handler(CommandHandler("team", team_cmd))
    app.add_handler(CommandHandler("tasks", tasks_cmd))
    app.add_handler(CommandHandler("projects", projects_cmd))
    app.add_handler(CommandHandler("settings", settings_cmd))
    app.add_handler(CallbackQueryHandler(settings_project_cb, pattern=r"^setp:"))
    app.add_handler(CallbackQueryHandler(settings_set_cb, pattern=r"^setf:"))
    app.add_handler(CommandHandler("done", done_cmd))
    app.add_handler(CommandHandler("extend", extend_cmd))
    app.add_handler(CommandHandler("digest", digest_cmd))
    app.add_handler(CommandHandler("report", report_cmd))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("cancel", cancel))
    app.add_handler(CallbackQueryHandler(extend_decision, pattern=r"^ext:"))
    app.add_handler(CallbackQueryHandler(quick_status, pattern=r"^qs:"))
    app.add_handler(CallbackQueryHandler(member_del, pattern=r"^del_member"))
    app.add_handler(CallbackQueryHandler(project_admin, pattern=r"^proj_"))
    # Подтверждение задачи из свободного текста (вне диалога /task)
    app.add_handler(CallbackQueryHandler(nl_confirm, pattern=r"^nl_confirm:"))
    # Свободный текст вне диалогов — последним (NL-маршрутизация по ролям)
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, free_text))
