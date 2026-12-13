from datetime import date, datetime, time, timedelta, timezone
import os
import json
import re
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy import and_, or_, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from database import get_db
from models import Group
from task_models import (PlannerItem, PlannerAttachment, PlannerReminder, PlannerCalendar, PlannerConnection,
                         PlannerExternalLink, PlannerReminderOverride, PlannerSyncJob)
from file_storage import FILE_READ_CHUNK_SIZE, planner_file_path, remove_file_quiet, safe_filename, unique_stored_name
from services.planner.items import cancel_reminders, local_datetime, queue_sync, schedule_fields, serialize, serialize_many, update_reminders, utc_now, zone
from services.planner.recurrence import validate_recurrence, normalize_recurrence, expand_calendar
from services.planner.recurrence import occurrence_key
from services.planner.reminder_policy import reconcile_item_reminders
from routers.planner_reminders import ReminderPreferences

from services.planner.routes import PlannerRoute
router = APIRouter(prefix="/tasks", tags=["Задачник"], route_class=PlannerRoute)


class TaskValues(BaseModel):
    title: str = Field(min_length=1, max_length=240)
    description: str = Field(default="", max_length=20000)
    kind: Literal["task", "event"] = "task"
    category: Literal["lesson", "substitution", "preparation", "event", "other"] = "preparation"
    status: Literal["open", "done", "cancelled"] = "open"
    date: str | None = None
    time: str | None = None
    end_date: str | None = None
    end_time: str | None = None
    timezone: str = "Europe/Kyiv"
    fold: Literal[0, 1] | None = None
    parent_id: str | None = None
    group_id: int | None = None
    google_enabled: bool = False
    google_calendar_id: int | None = None
    location: str = Field(default='', max_length=1000)
    recurrence: list[str] = Field(default_factory=list, max_length=20)
    attendees: list[dict] = Field(default_factory=list, max_length=100)
    meet_requested: bool = False
    color: str | None = Field(default=None, pattern=r"^#[0-9A-Fa-f]{6}$")
    reminder_preferences: ReminderPreferences | None = None


class CreateTask(TaskValues):
    request_id: UUID = Field(default_factory=uuid4)


class EditTask(BaseModel):
    revision: int = Field(ge=1)
    title: str | None = Field(default=None, min_length=1, max_length=240)
    description: str | None = Field(default=None, max_length=20000)
    kind: Literal["task", "event"] | None = None
    category: Literal["lesson", "substitution", "preparation", "event", "other"] | None = None
    status: Literal["open", "done", "cancelled"] | None = None
    date: str | None = None
    time: str | None = None
    end_date: str | None = None
    end_time: str | None = None
    timezone: str | None = None
    fold: Literal[0, 1] | None = None
    parent_id: str | None = None
    group_id: int | None = None
    google_enabled: bool | None = None
    google_calendar_id: int | None = None
    location: str | None = Field(default=None, max_length=1000)
    recurrence: list[str] | None = Field(default=None, max_length=20)
    attendees: list[dict] | None = Field(default=None, max_length=100)
    meet_requested: bool | None = None
    color: str | None = Field(default=None, pattern=r"^#[0-9A-Fa-f]{6}$")
    reminder_preferences: ReminderPreferences | None = None


class Revision(BaseModel):
    revision: int = Field(ge=1)


class EventColor(BaseModel):
    revision: int = Field(ge=1)
    color: str | None = Field(default=None, pattern=r"^#[0-9A-Fa-f]{6}$")


def get_item(db, item_id, writable=False):
    item = db.get(PlannerItem, item_id)
    if item is None:
        raise HTTPException(404, "Задачу не знайдено")
    if writable and item.read_only:
        raise HTTPException(403, "Цей календар доступний лише для перегляду. Створіть пов’язану задачу підготовки")
    return item


def validated_values(db, data, item_id=None):
    for key in ("title", "description", "kind", "category", "status", "timezone", "google_enabled"):
        if data.get(key) is None:
            raise HTTPException(422, f"Поле {key} не може бути порожнім")
    if not data["title"].strip():
        raise HTTPException(422, "Вкажіть назву задачі")
    if data["kind"] == "event" and data["status"] == "done":
        raise HTTPException(422, "Виконання позначається для задачі. Подію можна скасувати")
    if data.get("group_id") and db.get(Group, data["group_id"]) is None:
        raise HTTPException(422, "Групу не знайдено")
    if data.get("parent_id"):
        parent = get_item(db, data["parent_id"])
        existing = db.get(PlannerItem, item_id) if item_id else None
        same_parent = existing and existing.parent_id == parent.id
        if parent.id == item_id or (not same_parent and (parent.kind != "event" or parent.deleted_at)):
            raise HTTPException(422, "Підготовку можна пов’язати з наявною подією")
    values = {key: data[key] for key in ("title", "description", "kind", "category", "status", "parent_id", "group_id", "google_enabled")}
    values["title"] = values["title"].strip()
    values.update(schedule_fields(data))
    try:
        recurrence = normalize_recurrence(data.get('recurrence') or [], values)
    except (ValueError, TypeError):
        raise HTTPException(422, 'Перевірте дату завершення повторень')
    validate_recurrence(recurrence, values)
    attendees = []
    existing = db.get(PlannerItem, item_id) if item_id else None
    link = db.query(PlannerExternalLink).filter_by(item_id=item_id).first() if existing else None
    if existing and existing.source == 'google' and not values['google_enabled']:
        raise HTTPException(422, 'Подію Google можна видалити через кошик, але не від’єднати від календаря')
    calendar_id = data.get('google_calendar_id') or (link.calendar_id if link else None)
    if values['google_enabled']:
        calendar = db.get(PlannerCalendar, calendar_id) if calendar_id else None
        connection = (db.get(PlannerConnection, calendar.connection_id) if calendar else
                      db.query(PlannerConnection).filter(PlannerConnection.state.in_(['connected', 'error'])).first())
        if calendar_id is None and connection:
            managed = db.query(PlannerCalendar).filter_by(connection_id=connection.id, managed=1).first()
            calendar_id = managed.id if managed else None
        calendar = db.get(PlannerCalendar, calendar_id) if calendar_id else None
        same_target = bool(existing and existing.google_enabled and calendar_id and
            calendar_id == (link.calendar_id if link else existing.google_calendar_id))
        if not calendar:
            raise HTTPException(422, 'Підключіть Google та виберіть календар для синхронізації')
        if not same_target and (not connection or connection.state not in {'connected', 'error'} or not calendar.visible):
            raise HTTPException(422, 'Вибраний Google Календар недоступний. Оновіть список календарів')
        if calendar and not (calendar.managed or calendar.writable):
            raise HTTPException(403, 'У вас немає права редагування цього Google Календаря')
        if link and calendar_id != link.calendar_id:
            raise HTTPException(422, 'Перенесення події між календарями поки недоступне. Редагуйте її в поточному календарі')
    values['google_calendar_id'] = calendar_id if values['google_enabled'] else existing.google_calendar_id if link else None
    prior = {a.get('email', '').lower(): a for a in json.loads(existing.attendees or '[]')} if existing else {}
    for guest in data.get('attendees') or []:
        email = str(guest.get('email', '')).strip().lower()
        if len(email) > 254 or not re.fullmatch(r'[^\s@,;<>]+@[^\s@,;<>]+\.[^\s@,;<>]+', email):
            raise HTTPException(422, 'Перевірте email гостей')
        if email not in {a['email'] for a in attendees}:
            attendees.append({**prior.get(email, {}), 'email': email})
    meet_requested = bool(data.get('meet_requested'))
    if data['kind'] != 'event' and (recurrence or attendees or meet_requested):
        raise HTTPException(422, 'Повторення, гості та Meet доступні для подій')
    if (attendees or meet_requested) and not values['google_enabled']:
        raise HTTPException(422, 'Для гостей і Google Meet увімкніть синхронізацію з Google')
    if attendees or meet_requested:
        if not values['google_calendar_id']:
            raise HTTPException(422, 'Підключіть Google та виберіть календар у блоці Google Календар')
    values.update(location=(data.get('location') or '').strip(), recurrence=json.dumps(recurrence),
                  attendees=json.dumps(attendees), meet_requested=int(meet_requested),
                  color=data.get('color') or None)
    if values["google_enabled"] and not values["start_date"]:
        raise HTTPException(422, "Для Google Календаря потрібна дата")
    return values


@router.get("")
def list_tasks(start: date | None = None, end: date | None = None,
               bucket: Literal["calendar", "undated", "overdue", "trash", "all", "reminders"] = "calendar",
               q: str = Query(default="", max_length=240), category: str = "", source: str = "",
               completed: bool = False, timezone_name: str = "Europe/Kyiv",
               limit: int = Query(default=500, ge=1, le=1000), offset: int = Query(default=0, ge=0),
               db: Session = Depends(get_db), track_activity: bool = True):
    tz = zone(timezone_name)
    from services.planner.google_sync import touch_activity
    if track_activity:
        touch_activity()
    query = db.query(PlannerItem)
    visible_ids = db.query(PlannerExternalLink.item_id).join(PlannerCalendar, PlannerCalendar.id == PlannerExternalLink.calendar_id).join(PlannerConnection, PlannerConnection.id == PlannerCalendar.connection_id).filter(PlannerCalendar.visible == 1, PlannerConnection.state.in_(['connected', 'reauth', 'error']))
    query = query.filter(or_(PlannerItem.source != 'google', PlannerItem.id.in_(visible_ids)))
    hidden_calendars = db.query(PlannerCalendar.id).join(PlannerConnection, PlannerConnection.id == PlannerCalendar.connection_id).filter(
        PlannerCalendar.visible == 0, PlannerCalendar.managed == 0, PlannerConnection.state.in_(['connected', 'reauth', 'error']))
    query = query.filter(or_(PlannerItem.source == 'google', PlannerItem.google_enabled == 0,
                            PlannerItem.google_calendar_id.is_(None), PlannerItem.google_calendar_id.notin_(hidden_calendars)))
    query = query.filter(PlannerItem.deleted_at.isnot(None) if bucket == "trash" else PlannerItem.deleted_at.is_(None))
    if bucket != "trash" and not completed:
        query = query.filter(PlannerItem.status == "open")
    if q.strip():
        query = query.filter(PlannerItem.title.contains(q.strip(), autoescape=True))
    if category:
        query = query.filter(PlannerItem.category == category)
    if source:
        query = query.filter(PlannerItem.source == source)
    if bucket == "calendar":
        start = start or datetime.now(tz).date().replace(day=1)
        end = end or start + timedelta(days=42)
        if end <= start or (end - start).days > 370:
            raise HTTPException(422, "Виберіть діапазон до одного року")
        utc_start = datetime.combine(start, time(), tzinfo=tz).astimezone(timezone.utc).isoformat()
        utc_end = datetime.combine(end, time(), tzinfo=tz).astimezone(timezone.utc).isoformat()
        query = query.filter(or_(
            and_(PlannerItem.recurrence != '[]', PlannerItem.start_date < end.isoformat()),
            and_(PlannerItem.start_at.is_(None), PlannerItem.start_date < end.isoformat(), PlannerItem.end_date > start.isoformat()),
            and_(PlannerItem.start_at < utc_end, PlannerItem.end_at > utc_start),
        ))
    elif bucket == "undated":
        query = query.filter(PlannerItem.start_date.is_(None))
    elif bucket == "overdue":
        now = utc_now()
        query = query.filter(PlannerItem.kind == "task", PlannerItem.status == "open", or_(
            and_(PlannerItem.start_at.isnot(None), PlannerItem.start_at < now),
            and_(PlannerItem.start_at.is_(None), PlannerItem.start_date < datetime.now(tz).date().isoformat()),
        ))
    elif bucket == "reminders":
        missed_ids = db.query(PlannerReminder.item_id).filter(
            PlannerReminder.channel == "system", PlannerReminder.state == "missed")
        query = query.filter(PlannerItem.id.in_(missed_ids))
    if bucket == 'calendar':
        data = expand_calendar(query.order_by(PlannerItem.start_date).all(), db, start, end, tz)
        return {'items': data[offset:offset + limit], 'total': len(data), 'has_more': len(data) > offset + limit}
    total = query.count()
    items = query.order_by(PlannerItem.start_date, PlannerItem.start_at, PlannerItem.created_at).offset(offset).limit(limit).all()
    return {"items": serialize_many(items, db), "total": total, "has_more": total > offset + len(items)}


def _base_visible_tasks_query(db: Session):
    """Повертає базовий запит видимих задач/подій з урахуванням прихованих Google-календарів."""
    query = db.query(PlannerItem)
    visible_ids = (
        db.query(PlannerExternalLink.item_id)
        .join(PlannerCalendar, PlannerCalendar.id == PlannerExternalLink.calendar_id)
        .join(PlannerConnection, PlannerConnection.id == PlannerCalendar.connection_id)
        .filter(PlannerCalendar.visible == 1, PlannerConnection.state.in_(["connected", "reauth", "error"]))
    )
    query = query.filter(or_(PlannerItem.source != "google", PlannerItem.id.in_(visible_ids)))
    hidden_calendars = (
        db.query(PlannerCalendar.id)
        .join(PlannerConnection, PlannerConnection.id == PlannerCalendar.connection_id)
        .filter(
            PlannerCalendar.visible == 0,
            PlannerCalendar.managed == 0,
            PlannerConnection.state.in_(["connected", "reauth", "error"]),
        )
    )
    return query.filter(
        or_(
            PlannerItem.source == "google",
            PlannerItem.google_enabled == 0,
            PlannerItem.google_calendar_id.is_(None),
            PlannerItem.google_calendar_id.notin_(hidden_calendars),
        )
    )


@router.get("/counts")
def get_task_bucket_counts(timezone_name: str = "Europe/Kyiv", db: Session = Depends(get_db)):
    """Повертає лічильники вкладок задачника (без дати, прострочені, нагадування, кошик)."""
    tz = zone(timezone_name)
    base_active = _base_visible_tasks_query(db).filter(PlannerItem.deleted_at.is_(None))
    now_iso = utc_now()
    today_iso = datetime.now(tz).date().isoformat()

    undated_count = base_active.filter(
        PlannerItem.status == "open",
        PlannerItem.start_date.is_(None),
    ).count()

    overdue_count = base_active.filter(
        PlannerItem.kind == "task",
        PlannerItem.status == "open",
        or_(
            and_(PlannerItem.start_at.isnot(None), PlannerItem.start_at < now_iso),
            and_(PlannerItem.start_at.is_(None), PlannerItem.start_date < today_iso),
        ),
    ).count()

    missed_ids = db.query(PlannerReminder.item_id).filter(
        PlannerReminder.channel == "system",
        PlannerReminder.state == "missed",
    )
    reminders_count = base_active.filter(
        PlannerItem.status == "open",
        PlannerItem.id.in_(missed_ids),
    ).count()

    trash_count = _base_visible_tasks_query(db).filter(PlannerItem.deleted_at.isnot(None)).count()

    return {
        "undated": undated_count,
        "overdue": overdue_count,
        "reminders": reminders_count,
        "trash": trash_count,
    }


@router.get("/lessons")
def list_calendar_lessons(
    start: date | None = None,
    end: date | None = None,
    timezone_name: str = "Europe/Kyiv",
    db: Session = Depends(get_db),
):
    """Повертає розгорнутий список уроків Logika для опціонального відображення в сітці календаря."""
    from models import ParentReportLesson
    from routers.parents_report import (
        KYIV_TZ,
        WEEKDAY_MAP,
        _get_or_create_settings,
        _normalize_day,
        _normalize_time,
        _parse_iso_datetime,
        _telegram_group_for_lesson,
    )

    tz = zone(timezone_name)
    start = start or datetime.now(tz).date().replace(day=1)
    end = end or (start + timedelta(days=42))
    if end <= start or (end - start).days > 370:
        raise HTTPException(422, "Виберіть діапазон до одного року")

    settings = _get_or_create_settings(db)
    default_duration = (settings.default_duration_minutes if settings else 90) or 90
    lessons = db.query(ParentReportLesson).order_by(
        ParentReportLesson.row_order,
        ParentReportLesson.start_time,
    ).all()

    items = []
    total_days = (end - start).days
    from routers.parents_report import _logika_slots_for_lesson
    for lesson in lessons:
        duration = lesson.duration_minutes or default_duration
        tg = _telegram_group_for_lesson(db, lesson)
        postponed_start = _parse_iso_datetime(getattr(lesson, "postponed_start_at", None))
        postponed_from = (getattr(lesson, "postponed_from_date", None) or "").strip()

        # Додаємо перенесену дату, якщо вона потрапляє у вибраний діапазон календаря
        if postponed_start and start <= postponed_start.date() < end:
            end_dt = postponed_start + timedelta(minutes=duration)
            items.append({
                "id": f"logika-lesson:{lesson.id}:{postponed_start.date().isoformat()}:postponed",
                "lesson_id": lesson.id,
                "kind": "logika_lesson",
                "title": lesson.group_name or "Урок",
                "group_name": lesson.group_name or "",
                "course": lesson.course or "",
                "lesson_code": lesson.lesson_code or "",
                "lesson_title": lesson.lesson_title or lesson.topic or "",
                "date": postponed_start.date().isoformat(),
                "time": postponed_start.strftime("%H:%M"),
                "end_time": end_dt.strftime("%H:%M"),
                "start": postponed_start.isoformat(),
                "end": end_dt.isoformat(),
                "is_postponed": True,
                "is_paused": bool(lesson.is_paused),
                "telegram_group_id": tg.id if tg else None,
                "telegram_group_name": tg.name if tg else "",
            })

        # Якщо для групи є кешовані реальні слоти з Logika — показуємо саме їх у календарі
        cached_slots = _logika_slots_for_lesson(db, lesson)
        if cached_slots:
            for slot in cached_slots:
                s_dt = _parse_iso_datetime(slot.start_at)
                if not s_dt or not (start <= s_dt.date() < end):
                    continue
                e_dt = _parse_iso_datetime(slot.end_at) or (s_dt + timedelta(minutes=slot.duration_minutes or duration))
                items.append({
                    "id": f"logika-lesson:{lesson.id}:{slot.logika_schedule_id}",
                    "lesson_id": lesson.id,
                    "kind": "logika_lesson",
                    "title": lesson.group_name or "Урок",
                    "group_name": lesson.group_name or "",
                    "course": lesson.course or "",
                    "lesson_code": slot.lesson_code or lesson.lesson_code or "",
                    "lesson_title": slot.lesson_title or lesson.lesson_title or lesson.topic or "",
                    "date": s_dt.date().isoformat(),
                    "time": s_dt.strftime("%H:%M"),
                    "end_time": e_dt.strftime("%H:%M"),
                    "start": s_dt.isoformat(),
                    "end": e_dt.isoformat(),
                    "is_postponed": False,
                    "is_paused": bool(lesson.is_paused),
                    "telegram_group_id": tg.id if tg else None,
                    "telegram_group_name": tg.name if tg else "",
                })
            continue

        day_key = _normalize_day(lesson.day or "")
        weekday = WEEKDAY_MAP.get(day_key)
        if weekday is None:
            continue
        start_time_str = _normalize_time(lesson.start_time or "")
        try:
            hour, minute = [int(part) for part in start_time_str.split(":", 1)]
        except Exception:
            continue

        for offset_days in range(total_days):
            cur_date = start + timedelta(days=offset_days)
            if cur_date.weekday() != weekday:
                continue
            cur_iso = cur_date.isoformat()
            if postponed_from and cur_iso == postponed_from:
                continue
            start_dt = datetime.combine(cur_date, time(hour, minute), tzinfo=KYIV_TZ)
            end_dt = start_dt + timedelta(minutes=duration)
            items.append({
                "id": f"logika-lesson:{lesson.id}:{cur_iso}",
                "lesson_id": lesson.id,
                "kind": "logika_lesson",
                "title": lesson.group_name or "Урок",
                "group_name": lesson.group_name or "",
                "course": lesson.course or "",
                "lesson_code": lesson.lesson_code or "",
                "lesson_title": lesson.lesson_title or lesson.topic or "",
                "date": cur_iso,
                "time": start_dt.strftime("%H:%M"),
                "end_time": end_dt.strftime("%H:%M"),
                "start": start_dt.isoformat(),
                "end": end_dt.isoformat(),
                "is_postponed": False,
                "is_paused": bool(lesson.is_paused),
                "telegram_group_id": tg.id if tg else None,
                "telegram_group_name": tg.name if tg else "",
            })

    items.sort(key=lambda entry: entry["start"])
    return {"items": items}


@router.post("/overdue/move-today")
def move_overdue_tasks_to_today(timezone_name: str = "Europe/Kyiv", db: Session = Depends(get_db)):
    """Масово переносить усі редаговані прострочені задачі на сьогодні."""
    tz = zone(timezone_name)
    now_local = datetime.now(tz)
    today_date = now_local.date()
    today_iso = today_date.isoformat()
    now_utc_iso = utc_now()

    overdue_items = _base_visible_tasks_query(db).filter(
        PlannerItem.deleted_at.is_(None),
        PlannerItem.kind == "task",
        PlannerItem.status == "open",
        or_(
            and_(PlannerItem.start_at.isnot(None), PlannerItem.start_at < now_utc_iso),
            and_(PlannerItem.start_at.is_(None), PlannerItem.start_date < today_iso),
        ),
    ).all()

    moved = 0
    skipped = 0
    for item in overdue_items:
        if item.read_only or (item.recurrence and item.recurrence != "[]"):
            skipped += 1
            continue
        old_data = serialize(item)
        new_data = {**old_data, "date": today_iso, "end_date": today_iso}
        # Якщо задача з часом уже була сьогодні в минулому (або її старий час сьогодні вже минув) — ставимо на весь день сьогодні
        if old_data.get("time"):
            try:
                hour, minute = [int(part) for part in str(old_data["time"]).split(":", 1)]
                candidate = datetime.combine(today_date, time(hour, minute), tzinfo=tz)
                if candidate <= now_local:
                    new_data["time"] = None
                    new_data["end_time"] = None
            except Exception:
                new_data["time"] = None
                new_data["end_time"] = None

        try:
            values = validated_values(db, new_data, item.id)
        except HTTPException:
            skipped += 1
            continue

        values.update(updated_at=utc_now(), revision=item.revision + 1)
        for key, value in values.items():
            setattr(item, key, value)
        db.flush()
        update_reminders(db, item, old_data)
        queue_sync(db, item)
        moved += 1

    db.commit()
    return {
        "ok": True,
        "moved_count": moved,
        "skipped_count": skipped,
        "message": f"Перенесено на сьогодні: {moved}" if moved else "Немає задач для перенесення",
    }


@router.delete("/trash")
def empty_trash(db: Session = Depends(get_db)):
    """Остаточно очищує кошик (збереже лише записи, які ще очікують синхронізації видалення з Google)."""
    trashed = _base_visible_tasks_query(db).filter(PlannerItem.deleted_at.isnot(None)).all()
    if not trashed:
        return {"ok": True, "deleted_count": 0, "skipped_count": 0, "message": "Кошик вже порожній"}

    pending_sync_ids = {
        row[0]
        for row in db.query(PlannerSyncJob.item_id).filter(PlannerSyncJob.item_id.isnot(None)).all()
    }
    deleted_count = 0
    skipped_count = 0
    files_to_remove = []

    for item in trashed:
        if item.id in pending_sync_ids:
            skipped_count += 1
            continue
        attachments = db.query(PlannerAttachment).filter_by(item_id=item.id).all()
        for att in attachments:
            files_to_remove.append(planner_file_path(att.stored_filename))
            db.delete(att)
        db.query(PlannerReminder).filter_by(item_id=item.id).delete(synchronize_session=False)
        db.query(PlannerReminderOverride).filter_by(item_id=item.id).delete(synchronize_session=False)
        db.query(PlannerExternalLink).filter_by(item_id=item.id).delete(synchronize_session=False)
        db.delete(item)
        deleted_count += 1

    db.commit()
    for path in files_to_remove:
        remove_file_quiet(path)

    msg = f"Кошик очищено (видалено: {deleted_count})"
    if skipped_count:
        msg += f". Залишено {skipped_count} — очікують синхронізації з Google"
    return {
        "ok": True,
        "deleted_count": deleted_count,
        "skipped_count": skipped_count,
        "message": msg,
    }


@router.post("", status_code=201)
def create_task(payload: CreateTask, db: Session = Depends(get_db)):
    item_id = payload.request_id.hex
    existing = db.get(PlannerItem, item_id)
    if existing:
        return serialize(existing, db)
    values = validated_values(db, payload.model_dump())
    if payload.reminder_preferences is not None:
        values['reminder_preferences'] = serialize_reminder_override(payload.reminder_preferences)
    now = utc_now()
    item = PlannerItem(id=item_id, **values, created_at=now, updated_at=now,
                       completed_at=now if values["status"] == "done" else None)
    db.add(item)
    try:
        db.flush()
        reconcile_item_reminders(db, item)
        queue_sync(db, item)
        db.commit()
    except IntegrityError:
        db.rollback()
        existing = db.get(PlannerItem, item_id)
        if not existing:
            raise
        return serialize(existing, db)
    return serialize(item, db)


@router.get("/{item_id}")
def read_task(item_id: str, db: Session = Depends(get_db)):
    item = get_item(db, item_id)
    data = serialize(item, db)
    parent = db.get(PlannerItem, item.parent_id) if item.parent_id else None
    data['parent'] = serialize(parent) if parent else None
    data['preparations'] = serialize_many(db.query(PlannerItem).filter_by(parent_id=item.id, deleted_at=None).all(), db)
    data['attachments'] = [attachment_data(file) for file in db.query(PlannerAttachment).filter_by(item_id=item.id).order_by(PlannerAttachment.created_at).all()]
    return data


def attachment_data(file: PlannerAttachment):
    return {"id": file.id, "name": file.original_filename, "size": file.size, "content_type": file.content_type}


@router.post("/{item_id}/attachments", status_code=201)
async def add_attachment(item_id: str, file: UploadFile = File(...), db: Session = Depends(get_db)):
    item = get_item(db, item_id, writable=True)
    if item.deleted_at:
        raise HTTPException(409, "Спочатку відновіть задачу з кошика")
    if db.query(PlannerAttachment).filter_by(item_id=item_id).count() >= 10:
        raise HTTPException(422, "До одного запису можна додати не більше 10 файлів")
    name = safe_filename(file.filename, "вкладення")
    stored = unique_stored_name(name)
    path = planner_file_path(stored)
    size = 0
    try:
        with open(path, "wb") as output:
            while chunk := await file.read(FILE_READ_CHUNK_SIZE):
                size += len(chunk)
                if size > 25 * 1024 * 1024:
                    raise HTTPException(413, "Максимальний розмір файлу — 25 МБ")
                output.write(chunk)
        attachment = PlannerAttachment(item_id=item_id, original_filename=name, stored_filename=stored,
                                       content_type=file.content_type or "application/octet-stream", size=size, created_at=utc_now())
        db.add(attachment)
        db.commit()
        return attachment_data(attachment)
    except Exception:
        db.rollback()
        remove_file_quiet(path)
        raise
    finally:
        await file.close()


@router.get("/{item_id}/attachments/{attachment_id}")
def download_attachment(item_id: str, attachment_id: str, db: Session = Depends(get_db)):
    attachment = db.query(PlannerAttachment).filter_by(id=attachment_id, item_id=item_id).first()
    if not attachment:
        raise HTTPException(404, "Файл не знайдено")
    path = planner_file_path(attachment.stored_filename)
    if not os.path.isfile(path):
        raise HTTPException(404, "Файл не знайдено на диску")
    return FileResponse(path, media_type="application/octet-stream", filename=attachment.original_filename)


@router.delete("/{item_id}/attachments/{attachment_id}")
def delete_attachment(item_id: str, attachment_id: str, db: Session = Depends(get_db)):
    item = get_item(db, item_id, writable=True)
    if item.deleted_at:
        raise HTTPException(409, "Спочатку відновіть задачу з кошика")
    attachment = db.query(PlannerAttachment).filter_by(id=attachment_id, item_id=item_id).first()
    if not attachment:
        raise HTTPException(404, "Файл не знайдено")
    path = planner_file_path(attachment.stored_filename)
    db.delete(attachment)
    db.commit()
    remove_file_quiet(path)
    return {"ok": True}


@router.patch("/{item_id}")
def edit_task(item_id: str, payload: EditTask, db: Session = Depends(get_db)):
    item = get_item(db, item_id, writable=True)
    if item.deleted_at:
        raise HTTPException(409, "Спочатку відновіть задачу з кошика")
    old_data = serialize(item)
    data = {**old_data, **payload.model_dump(exclude_unset=True, exclude={"revision"})}
    # A partial date change keeps the original duration, including overnight events.
    if "date" in payload.model_fields_set and "end_date" not in payload.model_fields_set and data.get("date") and old_data.get("date"):
        try:
            shift = date.fromisoformat(data["date"]) - date.fromisoformat(old_data["date"])
        except (ValueError, TypeError):
            raise HTTPException(422, "Перевірте дату")
        data["end_date"] = (date.fromisoformat(old_data["end_date"]) + shift).isoformat() if old_data.get("end_date") else data["date"]
    if not data.get("date"):
        data.update(time=None, end_date=None, end_time=None)
    values = validated_values(db, data, item_id)
    if 'reminder_preferences' in payload.model_fields_set:
        values['reminder_preferences'] = serialize_reminder_override(payload.reminder_preferences)
    now = utc_now()
    values.update(updated_at=now, revision=payload.revision + 1,
                  completed_at=(item.completed_at or now) if values["status"] == "done" else None)
    changed = db.execute(update(PlannerItem).where(PlannerItem.id == item_id, PlannerItem.revision == payload.revision).values(**values))
    if changed.rowcount != 1:
        db.rollback()
        raise HTTPException(409, "Задача вже змінилася. Оновіть її перед збереженням")
    db.refresh(item)
    update_reminders(db, item, old_data)
    queue_sync(db, item)
    db.commit()
    return serialize(item, db)


@router.patch("/{item_id}/color")
def set_event_color(item_id: str, payload: EventColor, db: Session = Depends(get_db)):
    item = get_item(db, item_id, writable=True)
    if item.deleted_at:
        raise HTTPException(409, "Спочатку відновіть задачу з кошика")
    changed = db.execute(update(PlannerItem).where(PlannerItem.id == item_id, PlannerItem.revision == payload.revision).values(
        color=payload.color, updated_at=utc_now(), revision=payload.revision + 1))
    if changed.rowcount != 1:
        db.rollback()
        raise HTTPException(409, "Задача вже змінилася. Оновіть список")
    db.refresh(item)
    queue_sync(db, item)
    db.commit()
    return serialize(item, db)


def set_deleted(db, item_id, revision, deleted):
    item = get_item(db, item_id, writable=True)
    now = utc_now()
    changed = db.execute(update(PlannerItem).where(PlannerItem.id == item_id, PlannerItem.revision == revision).values(
        deleted_at=now if deleted else None, updated_at=now, revision=revision + 1))
    if changed.rowcount != 1:
        db.rollback()
        raise HTTPException(409, "Задача вже змінилася. Оновіть список")
    db.refresh(item)
    if deleted:
        cancel_reminders(db, item)
    else:
        reconcile_item_reminders(db, item)
    queue_sync(db, item)
    db.commit()
    return serialize(item, db)


@router.delete("/{item_id}")
def delete_task(item_id: str, revision: int = Query(ge=1), db: Session = Depends(get_db)):
    return set_deleted(db, item_id, revision, True)


@router.post("/{item_id}/restore")
def restore_task(item_id: str, payload: Revision, db: Session = Depends(get_db)):
    return set_deleted(db, item_id, payload.revision, False)


class ReminderRequest(BaseModel):
    revision: int = Field(ge=1)
    channel: Literal["system", "telegram"] = "system"
    date: str
    time: str
    fold: Literal[0, 1] | None = None


class ReminderPreferencesRequest(BaseModel):
    revision: int = Field(ge=1)
    reminder_preferences: ReminderPreferences | None = None
    occurrence_key: str | None = Field(default=None, max_length=80)


def serialize_reminder_override(preferences):
    values = preferences.model_dump(exclude_unset=True) if preferences is not None else None
    return json.dumps(values) if values else None


@router.put('/{item_id}/reminder-preferences')
def set_reminder_preferences(item_id: str, payload: ReminderPreferencesRequest, db: Session = Depends(get_db)):
    item = get_item(db, item_id)
    if item.deleted_at or item.revision != payload.revision:
        raise HTTPException(409, 'Оновіть подію перед зміною нагадувань')
    key = payload.occurrence_key
    if key:
        if not json.loads(item.recurrence or '[]'):
            raise HTTPException(422, 'Окреме повторення доступне тільки для серії')
        try:
            key = occurrence_key(key)
            if not item.start_at:
                date.fromisoformat(key)
            elif 'T' not in key:
                raise ValueError()
        except (ValueError, TypeError):
            raise HTTPException(422, 'Перевірте дату повторення')
    changed = db.execute(update(PlannerItem).where(PlannerItem.id == item_id,
        PlannerItem.revision == payload.revision).values(revision=payload.revision + 1))
    if changed.rowcount != 1:
        db.rollback()
        raise HTTPException(409, 'Подія вже змінилася. Оновіть її')
    preferences = serialize_reminder_override(payload.reminder_preferences)
    if key:
        row = db.query(PlannerReminderOverride).filter_by(item_id=item_id, occurrence_key=key).first()
        if preferences is None:
            if row:
                db.delete(row)
        elif row:
            row.preferences = preferences
        else:
            db.add(PlannerReminderOverride(item_id=item_id, occurrence_key=key, preferences=preferences))
    else:
        item.reminder_preferences = preferences
    pending_job = db.query(PlannerSyncJob).filter_by(item_id=item_id).first()
    if pending_job:
        pending_job.revision = item.revision
    db.flush()
    reconcile_item_reminders(db, item)
    db.commit()
    return serialize(item, db)


@router.post("/{item_id}/reminders")
def add_reminder(item_id: str, payload: ReminderRequest, db: Session = Depends(get_db)):
    item = get_item(db, item_id)
    if item.deleted_at or item.status != "open" or item.revision != payload.revision:
        raise HTTPException(409, "Оновіть задачу перед створенням нагадування")
    at = local_datetime(payload.date, payload.time, item.timezone, payload.fold)
    if at <= datetime.now(timezone.utc):
        raise HTTPException(422, "Виберіть майбутній час нагадування")
    previous = db.query(PlannerReminder).filter_by(item_id=item_id, channel=payload.channel,
                                                 remind_at=at.isoformat()).first()
    if previous and previous.channel == 'telegram' and previous.generated and previous.state == 'cancel_pending':
        raise HTTPException(409, 'Зачекайте, поки Telegram скасує попереднє нагадування, і спробуйте знову')
    if not previous:
        previous = PlannerReminder(item_id=item_id, channel=payload.channel, remind_at=at.isoformat(),
                                   revision=item.revision, updated_at=utc_now())
        db.add(previous)
    elif previous.state in {'cancelled', 'missed', 'error'}:
        previous.state, previous.error, previous.next_attempt_at = 'pending', None, None
        previous.random_id, previous.scheduled_message_id, previous.attempts = None, None, 0
        previous.revision, previous.updated_at = item.revision, utc_now()
    if previous.channel == 'telegram':
        # A manual request at the same time adopts the row and survives preset cleanup.
        previous.generated = 0
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
    return serialize(item, db)


@router.delete("/{item_id}/reminders/{reminder_id}")
def remove_reminder(item_id: str, reminder_id: str, db: Session = Depends(get_db)):
    reminder = db.get(PlannerReminder, reminder_id)
    if not reminder or reminder.item_id != item_id:
        raise HTTPException(404, "Нагадування не знайдено")
    reminder.state = "cancel_pending" if reminder.channel == "telegram" and (
        reminder.scheduled_message_id or reminder.random_id) else "cancelled"
    reminder.updated_at = utc_now()
    reminder.next_attempt_at = None
    db.commit()
    return serialize(get_item(db, item_id), db)
