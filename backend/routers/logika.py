import re
import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from database import SessionLocal, get_db
from logger import log_event
from models import (
    Group,
    LogikaSettings,
    ParentReportCourse,
    ParentReportCourseLesson,
    ParentReportGroupMap,
    ParentReportLesson,
)
from logika_client import LOGIKA_RECONNECT_MESSAGE, LogikaAuthError, LogikaClient, LogikaSessionExpired
from services.logika_session import LogikaSession
from startup_state import startup_state

router = APIRouter(prefix="/logika", tags=["Logika Backoffice"])
_sync_lock = asyncio.Lock()

UKR_DAYS = {0: "Пн", 1: "Вт", 2: "Ср", 3: "Чт", 4: "Пт", 5: "Сб", 6: "Нд"}

def _extract_lesson_code(title: str) -> str:
    if not title:
        return ""
    # Шукаємо М1У2, M1U2, М1У2.1, тощо
    match = re.search(r'([МMмm]\d+[\.\s]*[УUуu]\d+(?:\.\d+)?)', title)
    if match:
        raw = match.group(1).upper().replace("M", "М").replace("U", "У").replace(" ", "")
        # Залишаємо вигляд М2У4 або М4У6.1
        return raw
    match = re.search(r'(?:Урок\s*|У)(\d+)', title, re.IGNORECASE)
    if match:
        return f"У{match.group(1)}"
    return ""



class LoginRequest(BaseModel):
    login: str
    password: str


class UpdateSettingsRequest(BaseModel):
    auto_sync_enabled: Optional[bool] = None
    auto_fetch_absents: Optional[bool] = None


def get_or_create_logika_settings(db: Session) -> LogikaSettings:
    settings = db.query(LogikaSettings).first()
    if not settings:
        settings = LogikaSettings(
            auto_sync_enabled=1,
            auto_fetch_absents=1,
            last_sync_count=0,
        )
        db.add(settings)
        db.commit()
        db.refresh(settings)
    return settings


def get_authenticated_client(settings: LogikaSettings) -> LogikaClient:
    if not settings.login or not settings.password:
        raise HTTPException(status_code=400, detail="Акаунт Logika не налаштований")
    if not settings.access_token:
        raise HTTPException(status_code=401, detail=LOGIKA_RECONNECT_MESSAGE)
    return LogikaClient(
        access_token=settings.access_token,
        refresh_token=settings.refresh_token,
        xsrf_token=settings.xsrf_token,
        token_expires_at=settings.token_expires_at,
    )


def _reject_session(db, session, client):
    if session.save(db, client, rejected=True):
        log_event("WARNING", "Logika", LOGIKA_RECONNECT_MESSAGE)
    return HTTPException(status_code=401, detail=LOGIKA_RECONNECT_MESSAGE)


async def maintain_session():
    if _sync_lock.locked():
        return
    async with _sync_lock:
        with SessionLocal() as db:
            settings = db.query(LogikaSettings).first()
            if not settings or not all((settings.login, settings.password, settings.access_token, settings.refresh_token)):
                return
            client = get_authenticated_client(settings)
            expiry = client.access_expiry()
            renewal_due = expiry is not None and expiry <= datetime.now(timezone.utc) + timedelta(minutes=10)
            if expiry and not renewal_due and client.xsrf_token:
                return
            session = LogikaSession(settings)
            try:
                if renewal_due:
                    await session.request(db, client, client.refresh_access_token)
                else:
                    # Older sessions can lack an expiry. A small read lets the API tell us when to refresh.
                    await session.request(db, client, client.get_schedule, size=1, teacher_id=settings.teacher_id)
            except LogikaSessionExpired:
                _reject_session(db, session, client)
            except Exception as error:
                session.save(db, client)
                session.note_failure(db)
                log_event("WARNING", "Logika", f"Не вдалося продовжити сесію ({type(error).__name__})")
            else:
                session.save(db, client)
                session.note_success(db)


async def maintain_session_periodically():
    while True:
        await asyncio.sleep(5 * 60)
        try:
            await maintain_session()
        except Exception as error:
            log_event("WARNING", "Logika", f"Перевірку сесії буде повторено ({type(error).__name__})")


@router.get("/settings")
def get_settings(db: Session = Depends(get_db)):
    settings = get_or_create_logika_settings(db)
    return {
        "is_configured": bool(settings.login and settings.password),
        "login": settings.login or "",
        "teacher_name": settings.teacher_name or "",
        "teacher_id": settings.teacher_id,
        "auto_sync_enabled": bool(settings.auto_sync_enabled),
        "auto_fetch_absents": bool(settings.auto_fetch_absents),
        "last_sync_at": settings.last_sync_at,
        "last_sync_count": settings.last_sync_count,
        "last_error": settings.last_error,
        "has_active_token": bool(settings.access_token),
        "reconnect_required": bool(settings.login and settings.password and not settings.access_token),
    }


@router.post("/login")
async def login_logika(payload: LoginRequest, db: Session = Depends(get_db)):
    async with _sync_lock:
        return await asyncio.to_thread(_login_logika, payload, db)


def _login_logika(payload: LoginRequest, db: Session):
    login_str = payload.login.strip()
    password_str = payload.password.strip()
    if not login_str or not password_str:
        raise HTTPException(status_code=400, detail="Введіть логін та пароль")

    settings = get_or_create_logika_settings(db)
    client = LogikaClient(login=login_str, password=password_str)

    try:
        client.authenticate()
    except LogikaAuthError as err:
        settings.last_error = str(err)
        db.commit()
        raise HTTPException(status_code=401, detail=str(err))
    except Exception as err:
        settings.last_error = str(err)
        db.commit()
        log_event("ERROR", "Logika", f"Помилка входу: {err}")
        raise HTTPException(status_code=500, detail=f"Помилка підключення до Logika: {err}")

    # Отримуємо ім'я викладача з розкладу
    teacher_name = None
    teacher_id = None
    try:
        sched = client.get_schedule(page=0, size=5)
        if sched and len(sched) > 0:
            t_info = sched[0].get("teacher") or {}
            teacher_name = t_info.get("value")
            teacher_id = t_info.get("key")
    except LogikaSessionExpired as error:
        raise HTTPException(status_code=401, detail=str(error)) from None
    except Exception as e:
        log_event("WARNING", "Logika", f"Не вдалося отримати ім'я викладача: {e}")

    settings.login = login_str
    settings.password = password_str
    settings.access_token = client.access_token
    settings.refresh_token = client.refresh_token
    settings.xsrf_token = client.xsrf_token
    settings.token_expires_at = client.token_expires_at
    if teacher_name:
        settings.teacher_name = teacher_name
    if teacher_id:
        settings.teacher_id = teacher_id
    settings.last_error = None
    settings.updated_at = datetime.now().isoformat()
    db.commit()
    db.refresh(settings)

    startup_state.set("logika", "done", "Logika підключено")
    log_event("INFO", "Logika", f"Успішний вхід для викладача {teacher_name or login_str}")
    return {
        "success": True,
        "message": "Успішно авторизовано в Logika Backoffice",
        "teacher_name": settings.teacher_name or login_str,
        "teacher_id": settings.teacher_id,
    }


@router.post("/update-settings")
def update_settings(payload: UpdateSettingsRequest, db: Session = Depends(get_db)):
    settings = get_or_create_logika_settings(db)
    if payload.auto_sync_enabled is not None:
        settings.auto_sync_enabled = 1 if payload.auto_sync_enabled else 0
    if payload.auto_fetch_absents is not None:
        settings.auto_fetch_absents = 1 if payload.auto_fetch_absents else 0
    settings.updated_at = datetime.now().isoformat()
    db.commit()
    return {"success": True}


@router.post("/disconnect")
async def disconnect_logika(db: Session = Depends(get_db)):
    async with _sync_lock:
        return await asyncio.to_thread(_disconnect_logika, db)


def _disconnect_logika(db: Session):
    settings = get_or_create_logika_settings(db)
    settings.login = None
    settings.password = None
    settings.access_token = None
    settings.refresh_token = None
    settings.xsrf_token = None
    settings.token_expires_at = None
    settings.teacher_name = None
    settings.teacher_id = None
    settings.last_error = None
    settings.updated_at = datetime.now().isoformat()
    db.commit()
    startup_state.set("logika", "skipped", "Logika не підключена")
    log_event("INFO", "Logika", "Акаунт Logika відключено")
    return {"success": True, "message": "Акаунт Logika відключено"}


@router.post("/sync-schedule")
async def sync_schedule(db: Session = Depends(get_db)):
    async with _sync_lock:
        return await _sync_schedule(db)


async def _sync_schedule(db: Session):
    from routers.parents_report import KYIV_TZ, _parse_iso_datetime

    settings = get_or_create_logika_settings(db)
    client = get_authenticated_client(settings)
    session = LogikaSession(settings)

    try:
        # Only network work uses a worker thread; the database session stays here.
        raw_lessons = await session.request(
            db, client, client.get_schedule,
            page=0,
            size=100,
            teacher_id=settings.teacher_id,
            status="ACTIVE,RECRUITING",
            active=None,
            is_start_day_now=False,
            content_types="GROUP,INDIVIDUAL",
            all_pages=True,
        )
        session.save(db, client)

        # Перевіряємо фільтри також у відповіді API.
        groups_map = {}
        skipped = {"status": 0, "type": 0, "teacher": 0, "group": 0}
        for item in raw_lessons:
            if item.get("groupStatus") not in {"ACTIVE", "RECRUITING"}:
                skipped["status"] += 1
                continue
            if item.get("contentType") not in {"GROUP", "INDIVIDUAL"}:
                skipped["type"] += 1
                continue
            if settings.teacher_id and item.get("teacher", {}).get("key") != settings.teacher_id:
                skipped["teacher"] += 1
                continue
            g_key = item.get("group", {}).get("key")
            g_name = (item.get("group", {}).get("value") or "").strip()
            if not g_key or not g_name:
                skipped["group"] += 1
                continue
            if g_key not in groups_map:
                groups_map[g_key] = g_name

        today = datetime.now(KYIV_TZ).date()
        synced_count = 0
        updated_count = 0

        for g_key, g_name in groups_map.items():
            all_group_lessons = []
            try:
                all_group_lessons = await session.request(db, client, client.get_group_schedule, g_key)
            except LogikaSessionExpired:
                raise
            except Exception as err:
                if isinstance(err, httpx.HTTPStatusError) and err.response.status_code == 401:
                    raise
                log_event("WARNING", "Logika", f"Не вдалося отримати повний розклад групи {g_name}: {err}")

            if not all_group_lessons:
                continue

            dated_lessons = []
            for item in all_group_lessons:
                start = _parse_iso_datetime(item.get("start"))
                status = str(item.get("lessonStatus") or item.get("status") or "").upper()
                if not start or not item.get("id") or item.get("deleted") or status in {"CANCEL", "CANCELED", "CANCELLED", "DELETED"}:
                    continue
                if str((item.get("group") or {}).get("key")) != str(g_key):
                    continue
                if settings.teacher_id and str((item.get("teacher") or {}).get("key")) != str(settings.teacher_id):
                    continue
                dated_lessons.append((item, start))
            if not dated_lessons:
                continue
            dated_lessons.sort(key=lambda pair: pair[1])
            target_lesson, dt = next(
                (pair for pair in dated_lessons if pair[1].date() >= today), dated_lessons[-1],
            )

            schedule_id = target_lesson.get("id")
            lesson_title = (target_lesson.get("lesson", {}).get("value") or "").strip()
            lesson_code_str = _extract_lesson_code(lesson_title)

            day_str = UKR_DAYS.get(dt.weekday(), "")
            start_time_str = dt.strftime("%H:%M")

            duration_sec = target_lesson.get("duration") or 5400
            duration_min = max(30, duration_sec // 60)

            matches = db.query(ParentReportLesson).filter(ParentReportLesson.logika_group_id == g_key).all()
            if not matches:
                matches = db.query(ParentReportLesson).filter(
                    ParentReportLesson.logika_group_id.is_(None),
                    (ParentReportLesson.group_name == g_name) |
                    (ParentReportLesson.logika_schedule_id == schedule_id),
                ).all()
            if len(matches) > 1:
                log_event("WARNING", "Logika", f"Групу '{g_name}' не оновлено: знайдено декілька рядків розкладу з однаковим зв'язком")
                continue
            existing = matches[0] if matches else None

            if existing:
                db.refresh(existing)
                # 1. Завжди підтримуємо системний зв'язок з Logika
                existing.logika_group_id = g_key
                existing.logika_schedule_id = schedule_id

                # Номер уроку визначається за кодом у вибраному курсі, а не датою заняття.
                if lesson_code_str:
                    existing.lesson_code = lesson_code_str

                # 3. Базову назву уроку оновлюємо тільки якщо тема ще порожня
                if lesson_title and not existing.lesson_title:
                    existing.lesson_title = lesson_title

                # 5. День і час: НЕ збиваємо налаштування користувача, заповнюємо тільки якщо порожні
                if not existing.day and day_str:
                    existing.day = day_str
                if not existing.start_time and start_time_str:
                    existing.start_time = start_time_str
                if not existing.duration_minutes and duration_min:
                    existing.duration_minutes = duration_min

                # 6. Тема з Google Таблиці: якщо користувач вибрав курс, підтягуємо точний опис уроку з бази Google Таблиці!
                if existing.course:
                    try:
                        from routers.parents_report import _refresh_lesson_from_source_by_code
                        await _refresh_lesson_from_source_by_code(db, existing)
                    except Exception as ref_err:
                        log_event("WARNING", "Logika", f"Не вдалося оновити тему з Google Таблиці: {ref_err}")

                # 7. Збережена Telegram-група: перевіряємо мапінг, якщо ще не вибрана
                if not existing.telegram_group_id:
                    legacy = db.query(ParentReportGroupMap).filter(
                        ParentReportGroupMap.lesson_group_name == existing.group_name
                    ).first()
                    if legacy and legacy.telegram_group_id:
                        existing.telegram_group_id = legacy.telegram_group_id

                # НЕ ЧІПАЄМО: existing.telegram_group_id, existing.course, existing.last_report_date!
                updated_count += 1
            else:
                # Створюємо новий рядок ТІЛЬКИ якщо для цієї групи ще немає жодного запису
                legacy = db.query(ParentReportGroupMap).filter(
                    ParentReportGroupMap.lesson_group_name == g_name
                ).first()
                tg_id = legacy.telegram_group_id if legacy else None

                new_lesson = ParentReportLesson(
                    source_sheet="Logika Backoffice",
                    group_name=g_name,
                    course="",  # Користувач сам обирає потрібний курс з Google Таблиці
                    lesson_title=lesson_title,
                    lesson_code=lesson_code_str,
                    lesson_count="",
                    day=day_str,
                    start_time=start_time_str,
                    duration_minutes=duration_min,
                    logika_schedule_id=schedule_id,
                    logika_group_id=g_key,
                    telegram_group_id=tg_id,
                    absents="",
                    imported_at=datetime.now().isoformat(),
                )
                db.add(new_lesson)
                synced_count += 1

        # ЖОДНИХ видалень існуючих рядків розкладу!
        total_active = len(groups_map)
        settings.last_sync_at = datetime.now().isoformat()
        settings.last_sync_count = total_active
        settings.last_error = None
        session.save(db, client)
        db.commit()
        session.note_success(db, f"Logika: оновлено {updated_count}, додано {synced_count} груп")

        log_event("INFO", "Logika", f"Синхронізація розкладу: {total_active} груп (додано {synced_count}, оновлено {updated_count}); отримано {len(raw_lessons)} занять; пропущено {skipped}; статуси ACTIVE,RECRUITING; типи GROUP,INDIVIDUAL")
        return {
            "success": True,
            "added": synced_count,
            "updated": updated_count,
            "total": total_active,
            "message": f"Синхронізовано {total_active} груп викладача зі статусами «Активна» та «Йде набір»",
        }
    except asyncio.CancelledError:
        db.rollback()
        session.save(db, client)
        raise
    except LogikaSessionExpired:
        db.rollback()
        raise _reject_session(db, session, client) from None
    except Exception as e:
        db.rollback()
        session.save(db, client)
        session.note_failure(db)
        err_msg = str(e)
        log_event("ERROR", "Logika", f"Помилка синхронізації розкладу: {err_msg}")
        try:
            settings.last_error = err_msg
            db.commit()
        except Exception:
            pass
        raise HTTPException(status_code=500, detail=f"Помилка синхронізації розкладу: {err_msg}")

@router.post("/fetch-absents/{lesson_id}")
async def fetch_absents_for_lesson(lesson_id: int, db: Session = Depends(get_db)):
    async with _sync_lock:
        return await _fetch_absents_for_lesson(lesson_id, db)


async def _fetch_absents_for_lesson(lesson_id: int, db: Session):
    lesson = db.query(ParentReportLesson).filter(ParentReportLesson.id == lesson_id).first()
    if not lesson:
        raise HTTPException(status_code=404, detail="Урок не знайдено")
    if not lesson.logika_schedule_id or not lesson.logika_group_id:
        raise HTTPException(status_code=400, detail="Урок не прив'язаний до розкладу Logika")

    settings = get_or_create_logika_settings(db)
    client = get_authenticated_client(settings)
    session = LogikaSession(settings)

    try:
        from routers.parents_report import _parse_iso_datetime
        group_schedule = await session.request(db, client, client.get_group_schedule, lesson.logika_group_id)
        targets = [item for item in group_schedule
                   if str(item.get('id')) == str(lesson.logika_schedule_id)
                   and str((item.get('group') or {}).get('key')) == str(lesson.logika_group_id)]
        start = _parse_iso_datetime(targets[0].get('start')) if len(targets) == 1 else None
        if not start:
            raise ValueError('Не вдалося визначити дату заняття для перевірки складу групи')
        absents = await session.request(db, client, client.get_absent_students, lesson.logika_schedule_id,
            group_id=lesson.logika_group_id, lesson_date=start.date())
        session.save(db, client)
        absents_str = ", ".join(absents)
        lesson.absents = absents_str
        db.commit()
        session.note_success(db)
        return {
            "success": True,
            "absents": absents,
            "absents_text": absents_str,
        }
    except LogikaSessionExpired:
        db.rollback()
        raise _reject_session(db, session, client) from None
    except Exception as e:
        db.rollback()
        session.save(db, client)
        session.note_failure(db)
        log_event("ERROR", "Logika", f"Помилка отримання відсутніх для уроку {lesson_id}: {e}")
        raise HTTPException(status_code=500, detail=f"Помилка журналу Logika: {e}")
