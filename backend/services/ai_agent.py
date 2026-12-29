"""Ядро вбудованого ШІ-агента School Manager на базі Google Gemini Function Calling."""
import asyncio
from datetime import date, datetime, timedelta
import json
import random
from time import monotonic
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from fastapi import HTTPException
from sqlalchemy.orm import Session

from logger import log_event
from models import (
    AiAgentChat,
    AiAgentMessage,
    AiAgentPendingAction,
    AppLog,
    AutoMessage,
    Category,
    Group,
    ParentReportLesson,
    ParentReportLogikaSlot,
    ParentReportRun,
    ParentReportSettings,
    Template,
)
from task_models import PlannerItem

KYIV_TZ = ZoneInfo("Europe/Kyiv")
DEFAULT_MODEL = "gemini-2.5-flash"
MAX_TOOL_ROUNDS = 8
MAX_HISTORY_MESSAGES = 20

AVAILABLE_AGENT_MODELS = [
    {"value": "gemini-2.5-flash", "label": "Gemini 2.5 Flash (рекомендовано)"},
    {"value": "gemini-2.5-pro", "label": "Gemini 2.5 Pro (розумніший)"},
    {"value": "gemini-2.5-flash-lite", "label": "Gemini 2.5 Flash Lite (швидкий)"},
    {"value": "gemini-3-flash-preview", "label": "Gemini 3 Flash Preview"},
    {"value": "gemini-2.0-flash", "label": "Gemini 2.0 Flash"},
]

WEEKDAY_UK = {
    0: "понеділок",
    1: "вівторок",
    2: "середа",
    3: "четвер",
    4: "п'ятниця",
    5: "субота",
    6: "неділя",
}

AUTO_DAY_LABELS = {
    "daily": "щодня",
    "mon": "понеділок",
    "tue": "вівторок",
    "wed": "середа",
    "thu": "четвер",
    "fri": "п'ятниця",
    "sat": "субота",
    "sun": "неділя",
}

# Повний каталог інструментів програми, якими керує ШІ-агент
TOOL_DECLARATIONS: list[dict[str, Any]] = [
    {
        "name": "get_app_overview",
        "description": "Повертає загальний стан програми: підключення Telegram і Logika, кількість груп, сьогоднішні уроки, невідправлені звіти та найближчі авторозсилки.",
        "parameters": {"type": "OBJECT", "properties": {}},
    },
    {
        "name": "get_recent_logs",
        "description": "Читає останні записи з журналу подій програми (помилки, попередження або інформаційні події).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "limit": {"type": "INTEGER", "description": "Кількість записів (1..50, за замовчуванням 20)."},
                "level": {"type": "STRING", "description": "Фільтр за рівнем: ERROR, WARNING або INFO (необов'язково)."},
                "module": {"type": "STRING", "description": "Фільтр за модулем: Logika, ParentsReport, AutoMsg, System тощо."},
            },
        },
    },
    {
        "name": "list_groups",
        "description": "Повертає список усіх Telegram-груп програми (ID, назва, категорія, день/час). Використовуй перед відправкою повідомлень або створенням авторозсилок, щоб дізнатися точні ID груп.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "query": {"type": "STRING", "description": "Пошук за частиною назви групи або категорії (необов'язково)."},
            },
        },
    },
    {
        "name": "list_categories",
        "description": "Повертає список категорій Telegram-груп і кількість груп у кожній.",
        "parameters": {"type": "OBJECT", "properties": {}},
    },
    {
        "name": "get_today_lessons",
        "description": "Повертає список сьогоднішніх уроків викладача із точним часом, статусом (upcoming, in_progress, finished), темою, Telegram-групою та учнями на відпрацювання.",
        "parameters": {"type": "OBJECT", "properties": {}},
    },
    {
        "name": "get_lessons_schedule",
        "description": "Повертає весь розклад навчальних груп (ID уроку, назва групи, курс, день, час, пауза, перенесення, найближчі реальні дати Logika).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "query": {"type": "STRING", "description": "Фільтр за назвою групи або курсу (необов'язково)."},
            },
        },
    },
    {
        "name": "check_live_absents",
        "description": "Перевіряє прямо зараз у Logika, хто з учнів присутній, а хто ще не зайшов на урок, і формує готовий текст «Зараз відсутні: …» для менеджера.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "lesson_id": {"type": "INTEGER", "description": "ID уроку з get_today_lessons або get_lessons_schedule."},
                "lesson_date": {"type": "STRING", "description": "Дата уроку YYYY-MM-DD (необов'язково, за замовчуванням сьогодні)."},
            },
            "required": ["lesson_id"],
        },
    },
    {
        "name": "get_pending_reports",
        "description": "Повертає список завершених уроків, які очікують відправки звіту батькам.",
        "parameters": {"type": "OBJECT", "properties": {}},
    },
    {
        "name": "get_report_history",
        "description": "Повертає історію останніх відправлених звітів батькам (група, дата, відсутні, статус).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "limit": {"type": "INTEGER", "description": "Кількість записів (1..30, за замовчуванням 15)."},
                "group_query": {"type": "STRING", "description": "Фільтр за назвою групи (необов'язково)."},
            },
        },
    },
    {
        "name": "set_extra_makeup_students",
        "description": "Зберігає список додаткових учнів на відпрацювання для уроку (які були не на всьому уроці) перед відправкою звіту. Виконується одразу.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "lesson_id": {"type": "INTEGER", "description": "ID уроку."},
                "students": {"type": "STRING", "description": "Імена учнів через кому (або порожній рядок щоб очистити)."},
                "lesson_date": {"type": "STRING", "description": "Дата уроку YYYY-MM-DD (необов'язково)."},
            },
            "required": ["lesson_id", "students"],
        },
    },
    {
        "name": "postpone_lesson",
        "description": "Переносить найближчий урок групи на нову дату й час. Виконується одразу.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "lesson_id": {"type": "INTEGER", "description": "ID уроку."},
                "date": {"type": "STRING", "description": "Нова дата уроку YYYY-MM-DD."},
                "time": {"type": "STRING", "description": "Новий час початку HH:MM."},
            },
            "required": ["lesson_id", "date", "time"],
        },
    },
    {
        "name": "toggle_lesson_pause",
        "description": "Ставить навчальну групу на паузу (щоб автозвіти тимчасово не йшли) або знімає з паузи. Виконується одразу.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "lesson_id": {"type": "INTEGER", "description": "ID уроку."},
                "paused": {"type": "BOOLEAN", "description": "true — поставити на паузу, false — відновити."},
            },
            "required": ["lesson_id", "paused"],
        },
    },
    {
        "name": "propose_send_parent_report",
        "description": "Готує картку підтвердження для відправки звіту батькам у Telegram. Користувач підтвердить її кнопкою перед реальною відправкою.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "lesson_id": {"type": "INTEGER", "description": "ID уроку."},
                "lesson_date": {"type": "STRING", "description": "Дата уроку YYYY-MM-DD (необов'язково)."},
                "absents": {"type": "STRING", "description": "Відсутні учні через кому (якщо потрібно уточнити вручну)."},
                "extra_makeup_students": {"type": "STRING", "description": "Учні на відпрацювання (необов'язково)."},
            },
            "required": ["lesson_id"],
        },
    },
    {
        "name": "list_tasks",
        "description": "Читає задачі та події із Задачника і Календаря. Можна вказати діапазон дат або bucket (calendar, overdue, undated, all).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "bucket": {"type": "STRING", "description": "calendar, overdue, undated або all (за замовчуванням calendar)."},
                "start_date": {"type": "STRING", "description": "Початок періоду YYYY-MM-DD."},
                "end_date": {"type": "STRING", "description": "Кінець періоду YYYY-MM-DD."},
                "include_completed": {"type": "BOOLEAN", "description": "Чи включати виконані задачі (за замовчуванням false)."},
            },
        },
    },
    {
        "name": "create_task",
        "description": "Створює нову задачу або подію у Задачнику/Календарі. Виконується одразу.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "title": {"type": "STRING", "description": "Назва задачі чи події."},
                "kind": {"type": "STRING", "description": "task (задача) або event (подія в календарі)."},
                "date": {"type": "STRING", "description": "Дата YYYY-MM-DD (необов'язково для задачі без дати)."},
                "time": {"type": "STRING", "description": "Час початку HH:MM (необов'язково)."},
                "end_time": {"type": "STRING", "description": "Час завершення HH:MM (необов'язково)."},
                "category": {"type": "STRING", "description": "lesson, substitution, preparation, event або other."},
                "description": {"type": "STRING", "description": "Додатковий опис або нотатки."},
                "color": {"type": "STRING", "description": "Колір у форматі #rrggbb (необов'язково)."},
                "group_id": {"type": "INTEGER", "description": "ID прив'язаної Telegram-групи (необов'язково)."},
            },
            "required": ["title"],
        },
    },
    {
        "name": "update_task",
        "description": "Оновлює існуючу задачу або подію: переносить дату/час, змінює назву, опис або позначає виконаною (status='done'). Виконується одразу.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "task_id": {"type": "STRING", "description": "ID задачі з list_tasks."},
                "title": {"type": "STRING", "description": "Нова назва (необов'язково)."},
                "description": {"type": "STRING", "description": "Новий опис (необов'язково)."},
                "status": {"type": "STRING", "description": "open, done або cancelled (необов'язково)."},
                "date": {"type": "STRING", "description": "Нова дата YYYY-MM-DD (необов'язково)."},
                "time": {"type": "STRING", "description": "Новий час HH:MM (необов'язково)."},
                "end_time": {"type": "STRING", "description": "Новий час завершення HH:MM (необов'язково)."},
                "color": {"type": "STRING", "description": "Новий колір #rrggbb (необов'язково)."},
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "propose_delete_task",
        "description": "Готує картку підтвердження для видалення задачі/події з календаря в кошик.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "task_id": {"type": "STRING", "description": "ID задачі з list_tasks."},
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "list_telegram_scheduled",
        "description": "Читає список відкладених повідомлень прямо з Telegram (по всіх групах або для конкретної категорії/групи).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "group_id": {"type": "INTEGER", "description": "ID конкретної групи (необов'язково)."},
                "category_id": {"type": "INTEGER", "description": "ID категорії груп (необов'язково)."},
            },
        },
    },
    {
        "name": "propose_send_telegram_message",
        "description": "Готує картку підтвердження для відправки повідомлення в одну чи кілька Telegram-груп (одразу або у «Відкладені» Telegram на вказану дату й час). Завжди використовуй цей інструмент замість обіцянок відправити напряму!",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "group_ids": {
                    "type": "ARRAY",
                    "items": {"type": "INTEGER"},
                    "description": "Список ID Telegram-груп із list_groups.",
                },
                "message": {"type": "STRING", "description": "Готовий охайний текст повідомлення (підтримує <b>, <i>, <u> та переноси рядків)."},
                "schedule_date": {
                    "type": "STRING",
                    "description": "Дата й час відкладеної відправки у форматі YYYY-MM-DDTHH:MM (Київ). Залиш порожнім для миттєвої відправки.",
                },
            },
            "required": ["group_ids", "message"],
        },
    },
    {
        "name": "propose_update_telegram_scheduled",
        "description": "Готує картку підтвердження для перенесення часу або зміни тексту відкладеного повідомлення в Telegram.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "group_id": {"type": "INTEGER", "description": "ID групи."},
                "message_id": {"type": "INTEGER", "description": "ID відкладеного повідомлення з list_telegram_scheduled."},
                "schedule_date": {"type": "STRING", "description": "Нова дата й час YYYY-MM-DDTHH:MM."},
                "text": {"type": "STRING", "description": "Новий текст повідомлення (необов'язково)."},
            },
            "required": ["group_id", "message_id", "schedule_date"],
        },
    },
    {
        "name": "propose_delete_telegram_scheduled",
        "description": "Готує картку підтвердження для видалення відкладеного повідомлення з Telegram.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "group_id": {"type": "INTEGER", "description": "ID групи."},
                "message_id": {"type": "INTEGER", "description": "ID відкладеного повідомлення з list_telegram_scheduled."},
            },
            "required": ["group_id", "message_id"],
        },
    },
    {
        "name": "list_auto_messages",
        "description": "Повертає список регулярних автоповідомлень (розсилок за розкладом).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "active_only": {"type": "BOOLEAN", "description": "Тільки активні (необов'язково)."},
                "query": {"type": "STRING", "description": "Пошук за групою або текстом (необов'язково)."},
            },
        },
    },
    {
        "name": "toggle_auto_message",
        "description": "Ставить автоповідомлення на паузу або знову вмикає його. Виконується одразу.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "auto_message_id": {"type": "INTEGER", "description": "ID автоповідомлення."},
            },
            "required": ["auto_message_id"],
        },
    },
    {
        "name": "propose_create_auto_message",
        "description": "Готує картку підтвердження для створення нової регулярної авторозсилки (на одну або кілька груп).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "group_ids": {
                    "type": "ARRAY",
                    "items": {"type": "INTEGER"},
                    "description": "Список ID Telegram-груп.",
                },
                "message": {"type": "STRING", "description": "Текст автоповідомлення."},
                "send_day": {"type": "STRING", "description": "День: daily, mon, tue, wed, thu, fri, sat або sun."},
                "send_time": {"type": "STRING", "description": "Час відправки HH:MM."},
                "repeat_count": {"type": "INTEGER", "description": "Кількість повторів (0 — безкінечно, за замовчуванням 1)."},
            },
            "required": ["group_ids", "message", "send_day", "send_time"],
        },
    },
    {
        "name": "propose_delete_auto_message",
        "description": "Готує картку підтвердження для видалення автоповідомлення.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "auto_message_id": {"type": "INTEGER", "description": "ID автоповідомлення."},
            },
            "required": ["auto_message_id"],
        },
    },
    {
        "name": "list_templates",
        "description": "Повертає всі збережені шаблони повідомлень (ID, назва, текст).",
        "parameters": {"type": "OBJECT", "properties": {}},
    },
    {
        "name": "save_template",
        "description": "Створює новий або оновлює існуючий шаблон повідомлення. Виконується одразу.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "name": {"type": "STRING", "description": "Назва шаблону."},
                "text": {"type": "STRING", "description": "Текст шаблону."},
                "template_id": {"type": "INTEGER", "description": "ID шаблону для редагування (залиш порожнім, щоб створити новий)."},
            },
            "required": ["name", "text"],
        },
    },
    {
        "name": "propose_delete_template",
        "description": "Готує картку підтвердження для видалення шаблону повідомлення.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "template_id": {"type": "INTEGER", "description": "ID шаблону."},
            },
            "required": ["template_id"],
        },
    },
]

TOOL_FRIENDLY_LABELS = {
    "get_app_overview": "Перевірив статус програми",
    "get_recent_logs": "Переглянув журнал подій",
    "list_groups": "Перевірив список груп",
    "list_categories": "Перевірив категорії",
    "get_today_lessons": "Перевірив сьогоднішні уроки",
    "get_lessons_schedule": "Перевірив розклад уроків",
    "check_live_absents": "Перевірив відсутніх у Logika",
    "get_pending_reports": "Перевірив невідправлені звіти",
    "get_report_history": "Переглянув історію звітів",
    "set_extra_makeup_students": "Оновив список на відпрацювання",
    "postpone_lesson": "Переніс урок",
    "toggle_lesson_pause": "Змінив паузу уроку",
    "propose_send_parent_report": "Підготував відправку звіту (чекає підтвердження)",
    "list_tasks": "Переглянув календар і задачі",
    "create_task": "Створив задачу в календарі",
    "update_task": "Оновив задачу в календарі",
    "propose_delete_task": "Підготував видалення задачі (чекає підтвердження)",
    "list_telegram_scheduled": "Перевірив відкладені в Telegram",
    "propose_send_telegram_message": "Підготував повідомлення в Telegram (чекає підтвердження)",
    "propose_update_telegram_scheduled": "Підготував зміну відкладеного (чекає підтвердження)",
    "propose_delete_telegram_scheduled": "Підготував видалення відкладеного (чекає підтвердження)",
    "list_auto_messages": "Перевірив автоповідомлення",
    "toggle_auto_message": "Змінив статус автоповідомлення",
    "propose_create_auto_message": "Підготував нове автоповідомлення (чекає підтвердження)",
    "propose_delete_auto_message": "Підготував видалення автоповідомлення (чекає підтвердження)",
    "list_templates": "Переглянув шаблони",
    "save_template": "Зберіг шаблон повідомлення",
    "propose_delete_template": "Підготував видалення шаблону (чекає підтвердження)",
}


def _now_kyiv() -> datetime:
    return datetime.now(KYIV_TZ)


def _now_iso() -> str:
    return _now_kyiv().isoformat()


def _system_instruction() -> str:
    now = _now_kyiv()
    weekday_name = WEEKDAY_UK[now.weekday()]
    return (
        f"Ти — вбудований ШІ-агент програми School Manager для викладача школи програмування Logika.\n"
        f"Поточний локальний час (Київ): {now.strftime('%d.%m.%Y %H:%M')} ({weekday_name}, ISO {now.date().isoformat()}).\n\n"
        "Правила роботи:\n"
        "1. Завжди відповідай українською мовою — коротко, чітко, по суті та дружелюбно.\n"
        "2. Використовуй надані інструменти, щоб читати реальні дані програми; ніколи не вигадуй групи, ID, уроки чи статуси.\n"
        "3. Якщо користувач називає групу приблизно (наприклад «Пайтон» або «Дизайн»), спершу виклич list_groups або get_lessons_schedule, щоб знайти точний ID.\n"
        "4. Коли готуєш повідомлення в Telegram для батьків або учнів, оформлюй його охайно з логічними переносами рядків і доречними емодзі (без Markdown `**`, для жирного використовуй <b>...</b>, для підкреслення часу/дати <u>...</u>).\n"
        "5. Будь-яку відправку в Telegram (повідомлення, відкладені, звіти батькам), створення авторозсилок чи видалення оформлюй через відповідний інструмент propose_* — він покаже користувачу картку з кнопкою «Підтвердити». Після виклику propose_* коротко поясни, що картка готова і потрібно натиснути «Підтвердити».\n"
        "6. Читання даних, створення/оновлення задач у календарі, додавання учнів на відпрацювання, перенесення уроку, паузу та збереження шаблонів виконуй одразу без зайвих перепитувань, якщо всіх даних достатньо.\n"
        "7. Якщо даних недостатньо (наприклад, знайшлося 3 схожі групи й незрозуміло, в яку саме писати) — коротко перепитай користувача, перелічивши варіанти."
    )


def serialize_pending_action(action: AiAgentPendingAction) -> dict[str, Any]:
    try:
        payload = json.loads(action.payload_json or "{}")
    except Exception:
        payload = {}
    return {
        "id": action.id,
        "chat_id": action.chat_id,
        "action_type": action.action_type,
        "title": action.title,
        "summary": action.summary,
        "payload": payload,
        "status": action.status,
        "result_text": action.result_text or "",
        "created_at": action.created_at,
        "resolved_at": action.resolved_at,
    }


def serialize_message(msg: AiAgentMessage) -> dict[str, Any]:
    try:
        tool_calls = json.loads(msg.tool_calls_json or "[]")
    except Exception:
        tool_calls = []
    return {
        "id": msg.id,
        "chat_id": msg.chat_id,
        "role": msg.role,
        "content": msg.content,
        "tool_calls": tool_calls if isinstance(tool_calls, list) else [],
        "created_at": msg.created_at,
    }


def _create_pending_action(
    db: Session,
    chat_id: int,
    *,
    action_type: str,
    title: str,
    summary: str,
    payload: dict[str, Any],
) -> AiAgentPendingAction:
    action = AiAgentPendingAction(
        chat_id=chat_id,
        action_type=action_type,
        title=title,
        summary=summary,
        payload_json=json.dumps(payload, ensure_ascii=False),
        status="pending",
        created_at=_now_iso(),
    )
    db.add(action)
    db.commit()
    db.refresh(action)
    return action


async def execute_tool(
    name: str,
    args: dict[str, Any],
    db: Session,
    chat_id: int,
    created_actions: list[AiAgentPendingAction],
) -> dict[str, Any]:
    """Виконує один виклик інструменту агента та повертає структурований результат."""
    args = args if isinstance(args, dict) else {}

    if name == "get_app_overview":
        from routers.dashboard import get_dashboard_stats
        stats = get_dashboard_stats(db=db)
        return {
            "telegram_connected": bool(stats.get("telegram_connected")),
            "total_groups": stats.get("total_groups", 0),
            "scheduled_today_count": stats.get("scheduled_today_count", 0),
            "logika_connected": bool((stats.get("logika_info") or {}).get("connected")),
            "logika_standby": bool((stats.get("logika_info") or {}).get("standby")),
            "today_lessons": stats.get("today_lessons", []),
            "pending_reports_count": len((stats.get("reports_info") or {}).get("pending_reports", [])),
            "upcoming_messages": (stats.get("upcoming_messages") or [])[:5],
        }

    if name == "get_recent_logs":
        limit = max(1, min(50, int(args.get("limit") or 20)))
        query = db.query(AppLog)
        if args.get("level"):
            query = query.filter(AppLog.level == str(args["level"]).strip().upper())
        if args.get("module"):
            query = query.filter(AppLog.module.ilike(f"%{str(args['module']).strip()}%"))
        rows = query.order_by(AppLog.id.desc()).limit(limit).all()
        return {
            "logs": [
                {
                    "id": row.id,
                    "timestamp": row.timestamp,
                    "level": row.level,
                    "module": row.module,
                    "message": row.message,
                }
                for row in rows
            ]
        }

    if name == "list_groups":
        needle = str(args.get("query") or "").strip().casefold()
        groups = db.query(Group).order_by(Group.name).all()
        result = []
        for g in groups:
            cat_name = g.category.name if g.category else ""
            if needle and needle not in f"{g.name} {cat_name}".casefold():
                continue
            result.append({
                "id": g.id,
                "name": g.name,
                "category_id": g.category_id,
                "category_name": cat_name or None,
                "lesson_day": g.lesson_day,
                "lesson_time": g.lesson_time,
            })
        return {"count": len(result), "groups": result[:80]}

    if name == "list_categories":
        cats = db.query(Category).order_by(Category.name).all()
        return {
            "categories": [
                {"id": c.id, "name": c.name, "groups_count": len(c.groups)}
                for c in cats
            ]
        }

    if name == "get_today_lessons":
        from routers.dashboard import _collect_today_lessons
        from routers.parents_report import _get_or_create_settings
        p_settings = _get_or_create_settings(db)
        lessons = _collect_today_lessons(db, p_settings)
        return {"date": _now_kyiv().date().isoformat(), "lessons": lessons}

    if name == "get_lessons_schedule":
        from routers.parents_report import _get_or_create_settings, _serialize_lesson
        needle = str(args.get("query") or "").strip().casefold()
        p_settings = _get_or_create_settings(db)
        rows = db.query(ParentReportLesson).order_by(ParentReportLesson.row_order, ParentReportLesson.id).all()
        today_iso = _now_kyiv().date().isoformat()
        slots_by_lesson: dict[int, list[str]] = {}
        for slot in (
            db.query(ParentReportLogikaSlot)
            .filter(ParentReportLogikaSlot.lesson_date >= today_iso)
            .order_by(ParentReportLogikaSlot.start_at)
            .all()
        ):
            slots_by_lesson.setdefault(slot.lesson_id, []).append(f"{slot.lesson_date} {slot.start_at[11:16]}")
        items = []
        for row in rows:
            if needle and needle not in f"{row.group_name} {row.course or ''}".casefold():
                continue
            ser = _serialize_lesson(row, p_settings)
            items.append({
                "lesson_id": row.id,
                "group_name": row.group_name,
                "course": row.course or "",
                "day": row.day or "",
                "start_time": row.start_time or "",
                "lesson_code": row.lesson_code or "",
                "lesson_title": row.lesson_title or "",
                "telegram_group_id": row.telegram_group_id,
                "telegram_group_name": ser.get("telegram_group_name") or "",
                "is_paused": bool(row.is_paused),
                "postponed_start_at": ser.get("postponed_start_at") or "",
                "extra_makeup_students": ser.get("extra_makeup_students") or "",
                "upcoming_logika_dates": slots_by_lesson.get(row.id, [])[:4],
            })
        return {"count": len(items), "lessons": items}

    if name == "check_live_absents":
        from routers.logika import fetch_live_absents_for_lesson
        lesson_id = int(args["lesson_id"])
        lesson_date = str(args.get("lesson_date") or "").strip() or None
        return await fetch_live_absents_for_lesson(lesson_id, db=db, lesson_date=lesson_date)

    if name == "get_pending_reports":
        from routers.parents_report import _collect_pending, _get_or_create_settings
        p_settings = _get_or_create_settings(db)
        pending = _collect_pending(db, p_settings, include_report_delay=False)
        return {"count": len(pending), "pending_reports": pending}

    if name == "get_report_history":
        limit = max(1, min(30, int(args.get("limit") or 15)))
        needle = str(args.get("group_query") or "").strip().casefold()
        query = db.query(ParentReportRun).filter(ParentReportRun.is_test == 0).order_by(ParentReportRun.id.desc())
        rows = query.limit(100).all()
        items = []
        for run in rows:
            if needle and needle not in (run.lesson_group_name or "").casefold():
                continue
            items.append({
                "id": run.id,
                "lesson_id": run.lesson_id,
                "group_name": run.lesson_group_name,
                "lesson_date": run.lesson_date,
                "lesson_code": run.lesson_code or "",
                "absents": run.absents or "",
                "extra_makeup_students": run.extra_makeup_students or "",
                "status": run.status,
                "error": run.error or "",
                "created_at": run.created_at,
            })
            if len(items) >= limit:
                break
        return {"count": len(items), "runs": items}

    if name == "set_extra_makeup_students":
        from routers.parents_report import ExtraMakeupUpdateRequest, update_schedule_extra_makeup
        lesson_id = int(args["lesson_id"])
        students = str(args.get("students") or "").strip()
        raw_date = str(args.get("lesson_date") or "").strip()
        parsed_date = date.fromisoformat(raw_date) if raw_date else None
        updated = update_schedule_extra_makeup(
            lesson_id,
            ExtraMakeupUpdateRequest(extra_makeup_students=students, lesson_date=parsed_date),
            db=db,
        )
        return {
            "ok": True,
            "lesson_id": lesson_id,
            "group_name": updated.get("group_name"),
            "extra_makeup_students": updated.get("extra_makeup_students") or "",
        }

    if name == "postpone_lesson":
        from routers.parents_report import PostponeLessonRequest, postpone_schedule_row
        lesson_id = int(args["lesson_id"])
        updated = postpone_schedule_row(
            lesson_id,
            PostponeLessonRequest(date=str(args["date"]).strip(), time=str(args["time"]).strip()),
            db=db,
        )
        return {
            "ok": True,
            "lesson_id": lesson_id,
            "group_name": updated.get("group_name"),
            "postponed_start_at": updated.get("postponed_start_at"),
        }

    if name == "toggle_lesson_pause":
        from routers.parents_report import PauseLessonRequest, pause_schedule_row
        lesson_id = int(args["lesson_id"])
        paused = bool(args["paused"])
        updated = pause_schedule_row(lesson_id, PauseLessonRequest(paused=paused), db=db)
        return {
            "ok": True,
            "lesson_id": lesson_id,
            "group_name": updated.get("group_name"),
            "is_paused": bool(updated.get("is_paused")),
        }

    if name == "propose_send_parent_report":
        lesson_id = int(args["lesson_id"])
        lesson = db.get(ParentReportLesson, lesson_id)
        if not lesson:
            raise HTTPException(404, "Урок не знайдено")
        tg_group = db.get(Group, lesson.telegram_group_id) if lesson.telegram_group_id else None
        lesson_date = str(args.get("lesson_date") or "").strip() or _now_kyiv().date().isoformat()
        absents = str(args.get("absents") or "").strip() or None
        extra_makeup = str(args.get("extra_makeup_students") or "").strip() or None
        summary_parts = [f"Група: {lesson.group_name}", f"Дата: {lesson_date}"]
        if tg_group:
            summary_parts.append(f"Чат Telegram: {tg_group.name}")
        if absents is not None:
            summary_parts.append(f"Відсутні: {absents or 'усі присутні'}")
        if extra_makeup:
            summary_parts.append(f"На відпрацювання: {extra_makeup}")
        action = _create_pending_action(
            db,
            chat_id,
            action_type="send_report",
            title=f"Надіслати звіт батькам · {lesson.group_name}",
            summary="\n".join(summary_parts),
            payload={
                "lesson_id": lesson.id,
                "lesson_date": lesson_date,
                "absents": absents,
                "extra_makeup_students": extra_makeup,
                "group_name": lesson.group_name,
            },
        )
        created_actions.append(action)
        return {
            "requires_confirmation": True,
            "action_id": action.id,
            "message": "Картку підтвердження створено. Користувач має натиснути «Підтвердити».",
        }

    if name == "list_tasks":
        from routers.tasks import list_tasks as list_planner_tasks
        bucket = str(args.get("bucket") or "calendar").strip()
        if bucket not in {"calendar", "overdue", "undated", "all", "reminders", "trash"}:
            bucket = "calendar"
        start_val = date.fromisoformat(args["start_date"]) if args.get("start_date") else None
        end_val = date.fromisoformat(args["end_date"]) if args.get("end_date") else None
        if bucket == "calendar" and not start_val and not end_val:
            today_d = _now_kyiv().date()
            start_val = today_d
            end_val = today_d + timedelta(days=7)
        include_completed = bool(args.get("include_completed", False))
        res = list_planner_tasks(
            start=start_val,
            end=end_val,
            bucket=bucket,
            q="",
            category="",
            source="",
            completed=include_completed,
            timezone_name="Europe/Kyiv",
            limit=50,
            offset=0,
            db=db,
            track_activity=False,
        )
        items = [
            {
                "id": it.get("id"),
                "title": it.get("title"),
                "kind": it.get("kind"),
                "status": it.get("status"),
                "date": it.get("date"),
                "time": it.get("time"),
                "end_time": it.get("end_time"),
                "category": it.get("category"),
                "description": (it.get("description") or "")[:300],
                "color": it.get("color"),
            }
            for it in (res.get("items") or [])
        ]
        return {"count": len(items), "items": items}

    if name == "create_task":
        from routers.tasks import CreateTask, create_task as create_planner_task
        kind = str(args.get("kind") or "task").strip()
        if kind not in {"task", "event"}:
            kind = "task"
        category = str(args.get("category") or ("event" if kind == "event" else "preparation")).strip()
        if category not in {"lesson", "substitution", "preparation", "event", "other"}:
            category = "other"
        day_str = str(args.get("date") or "").strip() or None
        time_str = str(args.get("time") or "").strip() or None
        end_time_str = str(args.get("end_time") or "").strip() or None
        if kind == "event" and not day_str:
            day_str = _now_kyiv().date().isoformat()
        payload = CreateTask(
            title=str(args["title"]).strip(),
            description=str(args.get("description") or "").strip(),
            kind=kind,
            category=category,
            date=day_str,
            time=time_str,
            end_time=end_time_str,
            color=str(args.get("color")).strip() if args.get("color") else None,
            group_id=int(args["group_id"]) if args.get("group_id") else None,
        )
        created = create_planner_task(payload, db=db)
        return {
            "ok": True,
            "id": created["id"],
            "title": created["title"],
            "kind": created["kind"],
            "date": created.get("date"),
            "time": created.get("time"),
        }

    if name == "update_task":
        from routers.tasks import EditTask, edit_task as edit_planner_task
        task_id = str(args["task_id"]).strip()
        existing = db.get(PlannerItem, task_id)
        if not existing or existing.deleted_at:
            raise HTTPException(404, "Задачу не знайдено")
        patch_data: dict[str, Any] = {"revision": existing.revision}
        for field in ("title", "description", "status", "date", "time", "end_time", "color"):
            if field in args and args[field] is not None:
                patch_data[field] = str(args[field]).strip()
        updated = edit_planner_task(task_id, EditTask(**patch_data), db=db)
        return {
            "ok": True,
            "id": updated["id"],
            "title": updated["title"],
            "status": updated["status"],
            "date": updated.get("date"),
            "time": updated.get("time"),
        }

    if name == "propose_delete_task":
        task_id = str(args["task_id"]).strip()
        existing = db.get(PlannerItem, task_id)
        if not existing or existing.deleted_at:
            raise HTTPException(404, "Задачу не знайдено")
        action = _create_pending_action(
            db,
            chat_id,
            action_type="delete_task",
            title=f"Видалити із задачника · {existing.title}",
            summary=f"Запис «{existing.title}» буде переміщено в кошик.",
            payload={"task_id": existing.id, "title": existing.title},
        )
        created_actions.append(action)
        return {"requires_confirmation": True, "action_id": action.id}

    if name == "list_telegram_scheduled":
        from routers.messages import list_telegram_scheduled_messages
        group_id = int(args["group_id"]) if args.get("group_id") else None
        category_id = int(args["category_id"]) if args.get("category_id") else None
        return await list_telegram_scheduled_messages(group_id=group_id, category_id=category_id, db=db)

    if name == "propose_send_telegram_message":
        raw_ids = args.get("group_ids") or []
        group_ids = list(dict.fromkeys(int(x) for x in raw_ids if str(x).isdigit()))
        if not group_ids:
            raise HTTPException(400, "Вкажіть хоча б одну групу для відправки")
        groups = db.query(Group).filter(Group.id.in_(group_ids)).all()
        if not groups:
            raise HTTPException(404, "Вибрані групи не знайдено")
        message_text = str(args.get("message") or "").strip()
        if not message_text:
            raise HTTPException(400, "Текст повідомлення порожній")
        schedule_date = str(args.get("schedule_date") or "").strip() or None
        group_names = [g.name for g in groups]
        mode_title = (
            f"Додати у «Відкладені» Telegram ({len(groups)} гр.)"
            if schedule_date
            else f"Надіслати в Telegram ({len(groups)} гр.)"
        )
        summary = f"Групи: {', '.join(group_names)}"
        if schedule_date:
            summary += f"\nЗаплановано на: {schedule_date.replace('T', ' ')}"
        action = _create_pending_action(
            db,
            chat_id,
            action_type="send_telegram",
            title=mode_title,
            summary=summary,
            payload={
                "group_ids": [g.id for g in groups],
                "group_names": group_names,
                "message": message_text,
                "schedule_date": schedule_date or "",
            },
        )
        created_actions.append(action)
        return {
            "requires_confirmation": True,
            "action_id": action.id,
            "groups": group_names,
            "schedule_date": schedule_date,
        }

    if name == "propose_update_telegram_scheduled":
        group_id = int(args["group_id"])
        message_id = int(args["message_id"])
        schedule_date = str(args["schedule_date"]).strip()
        text_val = str(args.get("text")).strip() if args.get("text") is not None else None
        group = db.get(Group, group_id)
        if not group:
            raise HTTPException(404, "Групу не знайдено")
        action = _create_pending_action(
            db,
            chat_id,
            action_type="update_scheduled",
            title=f"Змінити відкладене · {group.name}",
            summary=f"Група: {group.name}\nНовий час: {schedule_date.replace('T', ' ')}",
            payload={
                "group_id": group.id,
                "group_name": group.name,
                "message_id": message_id,
                "schedule_date": schedule_date,
                "message": text_val if text_val is not None else "",
                "has_text_update": text_val is not None,
            },
        )
        created_actions.append(action)
        return {"requires_confirmation": True, "action_id": action.id}

    if name == "propose_delete_telegram_scheduled":
        group_id = int(args["group_id"])
        message_id = int(args["message_id"])
        group = db.get(Group, group_id)
        if not group:
            raise HTTPException(404, "Групу не знайдено")
        action = _create_pending_action(
            db,
            chat_id,
            action_type="delete_scheduled",
            title=f"Видалити відкладене · {group.name}",
            summary=f"Відкладене повідомлення #{message_id} буде видалено з Telegram-групи «{group.name}».",
            payload={"group_id": group.id, "group_name": group.name, "message_id": message_id},
        )
        created_actions.append(action)
        return {"requires_confirmation": True, "action_id": action.id}

    if name == "list_auto_messages":
        active_only = bool(args.get("active_only", False))
        needle = str(args.get("query") or "").strip().casefold()
        rows = db.query(AutoMessage).order_by(AutoMessage.id.desc()).all()
        items = []
        for am in rows:
            if active_only and not am.is_active:
                continue
            g = db.get(Group, am.group_id)
            g_name = g.name if g else f"Група #{am.group_id}"
            if needle and needle not in f"{g_name} {am.message or ''}".casefold():
                continue
            items.append({
                "id": am.id,
                "group_id": am.group_id,
                "group_name": g_name,
                "send_day": am.send_day,
                "send_time": am.send_time,
                "repeat_count": am.repeat_count,
                "sent_count": am.sent_count,
                "is_active": bool(am.is_active),
                "message": (am.message or "")[:250],
            })
        return {"count": len(items), "auto_messages": items[:50]}

    if name == "toggle_auto_message":
        from routers.auto_messages import toggle_auto_message as router_toggle_auto
        auto_id = int(args["auto_message_id"])
        res = await router_toggle_auto(auto_id, db=db)
        return res

    if name == "propose_create_auto_message":
        raw_ids = args.get("group_ids") or []
        group_ids = list(dict.fromkeys(int(x) for x in raw_ids if str(x).isdigit()))
        groups = db.query(Group).filter(Group.id.in_(group_ids)).all()
        if not groups:
            raise HTTPException(404, "Вибрані групи не знайдено")
        send_day = str(args.get("send_day") or "mon").strip().lower()
        if send_day not in AUTO_DAY_LABELS:
            send_day = "mon"
        send_time = str(args.get("send_time") or "18:00").strip()
        repeat_count = max(0, int(args.get("repeat_count") if args.get("repeat_count") is not None else 1))
        message_text = str(args.get("message") or "").strip()
        if not message_text:
            raise HTTPException(400, "Текст автоповідомлення порожній")
        group_names = [g.name for g in groups]
        day_label = AUTO_DAY_LABELS[send_day]
        repeat_label = "безкінечно" if repeat_count == 0 else f"{repeat_count} раз(и)"
        action = _create_pending_action(
            db,
            chat_id,
            action_type="create_auto_message",
            title=f"Створити автоповідомлення ({len(groups)} гр.)",
            summary=f"Групи: {', '.join(group_names)}\nГрафік: {day_label} о {send_time} · повторів: {repeat_label}",
            payload={
                "group_ids": [g.id for g in groups],
                "group_names": group_names,
                "message": message_text,
                "send_day": send_day,
                "send_time": send_time,
                "repeat_count": repeat_count,
            },
        )
        created_actions.append(action)
        return {"requires_confirmation": True, "action_id": action.id}

    if name == "propose_delete_auto_message":
        auto_id = int(args["auto_message_id"])
        am = db.get(AutoMessage, auto_id)
        if not am:
            raise HTTPException(404, "Автоповідомлення не знайдено")
        g = db.get(Group, am.group_id)
        g_name = g.name if g else f"Група #{am.group_id}"
        action = _create_pending_action(
            db,
            chat_id,
            action_type="delete_auto_message",
            title=f"Видалити автоповідомлення · {g_name}",
            summary=f"Авторозсилку #{am.id} ({AUTO_DAY_LABELS.get(am.send_day, am.send_day)} о {am.send_time}) буде видалено.",
            payload={"auto_message_id": am.id, "group_name": g_name},
        )
        created_actions.append(action)
        return {"requires_confirmation": True, "action_id": action.id}

    if name == "list_templates":
        rows = db.query(Template).order_by(Template.name).all()
        return {
            "count": len(rows),
            "templates": [
                {"id": t.id, "name": t.name, "text": (t.text or "")[:300]}
                for t in rows
            ],
        }

    if name == "save_template":
        t_name = str(args["name"]).strip()
        t_text = str(args["text"]).strip()
        if not t_name or not t_text:
            raise HTTPException(400, "Вкажіть назву і текст шаблону")
        template_id = int(args["template_id"]) if args.get("template_id") else None
        if template_id:
            tmpl = db.get(Template, template_id)
            if not tmpl:
                raise HTTPException(404, "Шаблон не знайдено")
            tmpl.name = t_name
            tmpl.text = t_text
            db.commit()
            db.refresh(tmpl)
            return {"ok": True, "id": tmpl.id, "name": tmpl.name, "updated": True}
        tmpl = Template(name=t_name, text=t_text)
        db.add(tmpl)
        db.commit()
        db.refresh(tmpl)
        return {"ok": True, "id": tmpl.id, "name": tmpl.name, "created": True}

    if name == "propose_delete_template":
        template_id = int(args["template_id"])
        tmpl = db.get(Template, template_id)
        if not tmpl:
            raise HTTPException(404, "Шаблон не знайдено")
        action = _create_pending_action(
            db,
            chat_id,
            action_type="delete_template",
            title=f"Видалити шаблон · {tmpl.name}",
            summary=f"Шаблон «{tmpl.name}» буде видалено назавжди.",
            payload={"template_id": tmpl.id, "name": tmpl.name},
        )
        created_actions.append(action)
        return {"requires_confirmation": True, "action_id": action.id}

    raise HTTPException(400, f"Невідомий інструмент агента: {name}")


async def execute_pending_action(
    action: AiAgentPendingAction,
    db: Session,
    *,
    override_message: str | None = None,
    override_schedule_date: str | None = None,
) -> AiAgentPendingAction:
    """Виконує дію після явного натискання кнопки «Підтвердити» користувачем."""
    if action.status != "pending":
        raise HTTPException(409, f"Цю дію вже оброблено ({action.status})")

    payload = json.loads(action.payload_json or "{}")
    if override_message is not None:
        payload["message"] = override_message.strip()
        if action.action_type == "update_scheduled":
            payload["has_text_update"] = True
    if override_schedule_date is not None:
        payload["schedule_date"] = override_schedule_date.strip()

    try:
        result_text = ""

        if action.action_type == "send_telegram":
            from routers.messages import _parse_schedule_date, _send_to_one_group
            from pyrogram_client import pyrogram_manager

            if not pyrogram_manager.is_connected:
                raise HTTPException(400, "Telegram не підключено. Авторизуйтесь у Налаштуваннях.")

            group_ids = payload.get("group_ids") or []
            groups = db.query(Group).filter(Group.id.in_(group_ids)).all()
            if not groups:
                raise HTTPException(404, "Вибрані групи не знайдено")
            message_text = str(payload.get("message") or "").strip()
            if not message_text:
                raise HTTPException(400, "Текст повідомлення порожній")
            raw_sched = str(payload.get("schedule_date") or "").strip()
            schedule_dt = _parse_schedule_date(raw_sched) if raw_sched else None

            ok_names = []
            failed = []
            for group in groups:
                res = await _send_to_one_group(
                    group,
                    message_text,
                    file_data_list=None,
                    sticker_items=None,
                    schedule_dt=schedule_dt,
                )
                if res.get("success"):
                    ok_names.append(group.name)
                else:
                    failed.append(f"{group.name}: {res.get('error') or 'помилка'}")

            if not ok_names:
                raise HTTPException(502, f"Не вдалося надіслати: {'; '.join(failed)}")
            if schedule_dt:
                result_text = f"Додано у «Відкладені» Telegram на {raw_sched.replace('T', ' ')} для: {', '.join(ok_names)}"
            else:
                result_text = f"Надіслано в Telegram у: {', '.join(ok_names)}"
            if failed:
                result_text += f" (помилки: {'; '.join(failed)})"
            log_event("INFO", "AIAgent", result_text)

        elif action.action_type == "update_scheduled":
            from routers.messages import ScheduledMessageUpdateRequest, update_telegram_scheduled_message
            req = ScheduledMessageUpdateRequest(
                schedule_date=str(payload["schedule_date"]).strip(),
                text=payload.get("message") if payload.get("has_text_update") else None,
            )
            res = await update_telegram_scheduled_message(
                int(payload["group_id"]),
                int(payload["message_id"]),
                req,
                db=db,
            )
            result_text = res.get("message") or "Відкладене повідомлення оновлено"

        elif action.action_type == "delete_scheduled":
            from routers.messages import delete_telegram_scheduled_message
            res = await delete_telegram_scheduled_message(
                int(payload["group_id"]),
                int(payload["message_id"]),
                db=db,
            )
            result_text = res.get("message") or "Відкладене повідомлення видалено з Telegram"

        elif action.action_type == "send_report":
            from routers.parents_report import SendReportRequest, send_report
            req = SendReportRequest(
                lesson_id=int(payload["lesson_id"]),
                lesson_date=payload.get("lesson_date") or None,
                absents=payload.get("absents"),
                extra_makeup_students=payload.get("extra_makeup_students"),
            )
            await send_report(req, db=db)
            result_text = f"Звіт для «{payload.get('group_name') or payload['lesson_id']}» успішно надіслано батькам"

        elif action.action_type == "create_auto_message":
            from routers.auto_messages import schedule_auto_message, schedule_created_auto_message_in_telegram
            group_ids = payload.get("group_ids") or []
            groups = db.query(Group).filter(Group.id.in_(group_ids)).all()
            if not groups:
                raise HTTPException(404, "Вибрані групи не знайдено")
            message_text = str(payload.get("message") or "").strip()
            if not message_text:
                raise HTTPException(400, "Текст автоповідомлення порожній")
            created_ids = []
            for group in groups:
                am = AutoMessage(
                    group_id=group.id,
                    message=message_text,
                    send_day=str(payload.get("send_day") or "mon"),
                    send_time=str(payload.get("send_time") or "18:00"),
                    repeat_count=max(0, int(payload.get("repeat_count") or 0)),
                    sent_count=0,
                    is_active=1,
                )
                db.add(am)
                db.flush()
                created_ids.append(am.id)
            db.commit()
            for am_id in created_ids:
                am = db.get(AutoMessage, am_id)
                if am:
                    schedule_auto_message(am)
                    try:
                        await schedule_created_auto_message_in_telegram(am.id)
                    except Exception:
                        pass
            result_text = f"Створено {len(created_ids)} автоповідомлень ({AUTO_DAY_LABELS.get(payload.get('send_day'), '')} о {payload.get('send_time')})"
            log_event("INFO", "AIAgent", result_text)

        elif action.action_type == "delete_auto_message":
            from routers.auto_messages import delete_auto_message
            await delete_auto_message(int(payload["auto_message_id"]), db=db)
            result_text = f"Автоповідомлення для «{payload.get('group_name') or payload['auto_message_id']}» видалено"

        elif action.action_type == "delete_template":
            from routers.templates import delete_template
            delete_template(int(payload["template_id"]), db=db)
            result_text = f"Шаблон «{payload.get('name') or payload['template_id']}» видалено"

        elif action.action_type == "delete_task":
            from routers.tasks import delete_task
            task_id = str(payload["task_id"])
            item = db.get(PlannerItem, task_id)
            if not item or item.deleted_at:
                raise HTTPException(404, "Задачу вже видалено")
            delete_task(task_id, revision=item.revision, db=db)
            result_text = f"Задачу «{payload.get('title') or task_id}» переміщено в кошик"

        else:
            raise HTTPException(400, f"Невідомий тип дії: {action.action_type}")

        action.payload_json = json.dumps(payload, ensure_ascii=False)
        action.status = "confirmed"
        action.result_text = result_text
        action.resolved_at = _now_iso()
        db.commit()
        db.refresh(action)
        return action

    except HTTPException as err:
        db.rollback()
        action = db.get(AiAgentPendingAction, action.id)
        if action:
            action.status = "failed"
            action.result_text = str(err.detail)
            action.resolved_at = _now_iso()
            db.commit()
        raise
    except Exception as err:
        db.rollback()
        action = db.get(AiAgentPendingAction, action.id)
        if action:
            action.status = "failed"
            action.result_text = str(err)
            action.resolved_at = _now_iso()
            db.commit()
        raise HTTPException(500, f"Помилка виконання дії: {err}") from err


async def _call_gemini(
    client: httpx.AsyncClient,
    url: str,
    api_key: str,
    body: dict[str, Any],
    model: str,
) -> httpx.Response:
    for attempt in range(3):
        started = monotonic()
        response = await client.post(
            url,
            headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
            json=body,
        )
        log_event(
            "WARNING" if response.status_code >= 400 else "INFO",
            "AIAgent",
            f"Agent: {model}, HTTP {response.status_code}, спроба {attempt + 1}/3, {monotonic() - started:.2f} с",
        )
        if response.status_code not in {429, 503} or attempt == 2:
            return response
        delay = (2 ** attempt) + random.uniform(0, 0.5)
        await asyncio.sleep(delay)
    return response


def _build_conversation_contents(db: Session, chat_id: int) -> list[dict[str, Any]]:
    messages = (
        db.query(AiAgentMessage)
        .filter(AiAgentMessage.chat_id == chat_id)
        .order_by(AiAgentMessage.id.desc())
        .limit(MAX_HISTORY_MESSAGES)
        .all()
    )
    messages.reverse()
    contents: list[dict[str, Any]] = []
    for msg in messages:
        role = "model" if msg.role == "assistant" else "user"
        text = (msg.content or "").strip()
        if not text:
            continue
        contents.append({"role": role, "parts": [{"text": text}]})
    return contents


def _extract_title_from_prompt(text: str) -> str:
    clean = " ".join(str(text or "").split()).strip()
    if not clean:
        return "Новий чат"
    return clean[:52] + ("…" if len(clean) > 52 else "")


async def run_agent_turn(
    db: Session,
    chat: AiAgentChat,
    user_text: str,
    *,
    model_override: str | None = None,
) -> dict[str, Any]:
    """Обробляє одне повідомлення користувача у діалозі з ШІ-агентом (multi-turn tool calling)."""
    clean_text = str(user_text or "").strip()
    if not clean_text:
        raise HTTPException(400, "Введіть запит для ШІ-агента")

    settings = db.query(ParentReportSettings).first()
    api_key = ((settings.google_ai_api_key if settings else "") or "").strip()
    if not api_key:
        raise HTTPException(400, "Додайте Google AI API key у Налаштуваннях, щоб користуватися ШІ-агентом")

    model = (model_override or (settings.google_ai_model if settings else "") or DEFAULT_MODEL).strip() or DEFAULT_MODEL
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

    # Зберігаємо повідомлення користувача і оновлюємо назву чату, якщо це перший запит
    now_iso = _now_iso()
    existing_count = db.query(AiAgentMessage).filter(AiAgentMessage.chat_id == chat.id).count()
    user_msg = AiAgentMessage(
        chat_id=chat.id,
        role="user",
        content=clean_text,
        created_at=now_iso,
    )
    db.add(user_msg)
    if existing_count == 0 or chat.title == "Новий чат":
        chat.title = _extract_title_from_prompt(clean_text)
    chat.updated_at = now_iso
    db.commit()
    db.refresh(user_msg)

    contents = _build_conversation_contents(db, chat.id)
    executed_steps: list[dict[str, Any]] = []
    created_actions: list[AiAgentPendingAction] = []
    final_text = ""

    async with httpx.AsyncClient(timeout=75.0) as client:
        for _round in range(MAX_TOOL_ROUNDS):
            body = {
                "systemInstruction": {"parts": [{"text": _system_instruction()}]},
                "contents": contents,
                "tools": [{"functionDeclarations": TOOL_DECLARATIONS}],
                "generationConfig": {"temperature": 0.35},
            }
            try:
                response = await asyncio.wait_for(_call_gemini(client, url, api_key, body, model), timeout=75.0)
            except (asyncio.TimeoutError, httpx.TimeoutException) as error:
                raise HTTPException(504, "Google AI не відповів вчасно. Спробуйте ще раз.") from error
            except httpx.HTTPError as error:
                raise HTTPException(502, f"Помилка з'єднання з Google AI: {error}") from error

            if response.status_code == 503:
                raise HTTPException(
                    503,
                    f"Модель {model} зараз перевантажена (HTTP 503). Спробуйте ще раз або перемкніть модель у шапці агента.",
                )
            if response.status_code == 429:
                raise HTTPException(
                    429,
                    "Перевищено ліміт запитів Google AI API. Зачекайте хвилину або виберіть іншу модель.",
                )
            if response.status_code >= 400:
                raise HTTPException(502, f"Google AI повернув помилку HTTP {response.status_code}: {response.text[:400]}")

            data = response.json()
            candidates = data.get("candidates") or []
            if not candidates:
                raise HTTPException(502, "Google AI повернув порожню відповідь")

            model_content = candidates[0].get("content") or {}
            parts = model_content.get("parts") or []
            fn_calls = [part["functionCall"] for part in parts if isinstance(part, dict) and part.get("functionCall")]
            text_parts = [str(part.get("text") or "") for part in parts if isinstance(part, dict) and part.get("text")]

            if not fn_calls:
                final_text = "".join(text_parts).strip()
                break

            # Зберігаємо хід моделі повністю (включно з можливими thoughtSignature для Gemini 2.5/3)
            contents.append({"role": "model", "parts": parts})

            tool_response_parts = []
            for call in fn_calls:
                fn_name = str(call.get("name") or "")
                fn_args = call.get("args") or {}
                label = TOOL_FRIENDLY_LABELS.get(fn_name, fn_name)
                try:
                    tool_result = await execute_tool(fn_name, fn_args, db, chat.id, created_actions)
                    executed_steps.append({"tool": fn_name, "label": label, "ok": True})
                    tool_response_parts.append({
                        "functionResponse": {
                            "name": fn_name,
                            "response": {"result": tool_result},
                        }
                    })
                except HTTPException as err:
                    executed_steps.append({"tool": fn_name, "label": label, "ok": False, "error": str(err.detail)})
                    tool_response_parts.append({
                        "functionResponse": {
                            "name": fn_name,
                            "response": {"error": str(err.detail)},
                        }
                    })
                except Exception as err:
                    executed_steps.append({"tool": fn_name, "label": label, "ok": False, "error": str(err)})
                    tool_response_parts.append({
                        "functionResponse": {
                            "name": fn_name,
                            "response": {"error": str(err)},
                        }
                    })

            contents.append({"role": "user", "parts": tool_response_parts})

    if not final_text:
        if created_actions:
            final_text = "Підготував дію нижче. Перевірте деталі та натисніть «Підтвердити»."
        elif executed_steps:
            final_text = "Готово! Усі кроки виконано."
        else:
            final_text = "Не вдалося сформувати відповідь. Спробуйте переформулювати запит."

    assistant_msg = AiAgentMessage(
        chat_id=chat.id,
        role="assistant",
        content=final_text,
        tool_calls_json=json.dumps(executed_steps, ensure_ascii=False) if executed_steps else None,
        created_at=_now_iso(),
    )
    db.add(assistant_msg)
    chat.updated_at = assistant_msg.created_at
    db.commit()
    db.refresh(assistant_msg)

    mutated = any(
        step["ok"] and step["tool"] in {
            "create_task", "update_task", "set_extra_makeup_students",
            "postpone_lesson", "toggle_lesson_pause", "toggle_auto_message", "save_template",
        }
        for step in executed_steps
    )

    return {
        "chat": {
            "id": chat.id,
            "title": chat.title,
            "created_at": chat.created_at,
            "updated_at": chat.updated_at,
        },
        "user_message": serialize_message(user_msg),
        "assistant_message": serialize_message(assistant_msg),
        "pending_actions": [serialize_pending_action(a) for a in created_actions],
        "mutated": mutated,
    }
