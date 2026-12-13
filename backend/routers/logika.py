import re
import asyncio
import time as time_module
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
    ParentReportLogikaSlot,
)
from logika_client import (
    LOGIKA_RECONNECT_MESSAGE,
    LOGIKA_STANDBY_MESSAGE,
    LogikaAuthError,
    LogikaClient,
    LogikaSessionExpired,
)
from services.logika_session import (
    BACKGROUND_LOGIN_COOLDOWN_SECONDS,
    LogikaSession,
    credential_lock,
    find_active_or_imminent_lesson,
)
from startup_state import startup_state

router = APIRouter(prefix="/logika", tags=["Logika Backoffice"])
_sync_lock = asyncio.Lock()
_SESSION_CHECK_SECONDS = 30
_SESSION_RETRY_SECONDS = 60
_LEGACY_SESSION_PROBE_SECONDS = 5 * 60
_DAILY_SCHEDULE_SYNC_INTERVAL_SECONDS = 12 * 3600
_DAILY_SCHEDULE_SYNC_RETRY_SECONDS = 30 * 60
_LOGIKA_SLOT_PAST_DAYS = 14
_LOGIKA_SLOT_FUTURE_DAYS = 60
_last_daily_sync_attempt_monotonic = 0.0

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


def _reject_session(db, session, client, error=None):
    if session.save(db, client, rejected=True):
        reason = getattr(error, "reason", None)
        detail = f" ({reason})" if reason else ""
        log_event("WARNING", "Logika", f"Logika відхилила збережену сесію{detail}. {LOGIKA_RECONNECT_MESSAGE}")
    return HTTPException(status_code=401, detail=LOGIKA_RECONNECT_MESSAGE)


async def maintain_session() -> float:
    async with credential_lock:
        with SessionLocal() as db:
            settings = db.query(LogikaSettings).first()
            if not settings or not all((settings.login, settings.password, settings.access_token, settings.refresh_token)):
                return _SESSION_CHECK_SECONDS
            client = get_authenticated_client(settings)
            expiry = client.access_expiry()
            seconds_to_expiry = (expiry - datetime.now(timezone.utc)).total_seconds() if expiry else None
            renewal_due = seconds_to_expiry is not None and seconds_to_expiry <= 0
            if seconds_to_expiry is not None and not renewal_due and client.xsrf_token:
                return min(_SESSION_CHECK_SECONDS, seconds_to_expiry)
            session = LogikaSession(settings)
            try:
                if renewal_due:
                    await session.request(db, client, client.refresh_access_token)
                else:
                    # A small read covers legacy sessions and restores a missing CSRF token.
                    await session.request(db, client, client.get_schedule, size=1, teacher_id=settings.teacher_id)
            except LogikaSessionExpired as error:
                _reject_session(db, session, client, error)
                return _SESSION_CHECK_SECONDS
            except Exception as error:
                session.save(db, client)
                session.note_failure(db)
                detail = (f"HTTP {error.response.status_code}" if isinstance(error, httpx.HTTPStatusError)
                          else type(error).__name__)
                log_event("WARNING", "Logika", f"Не вдалося продовжити сесію ({detail})")
                return _SESSION_RETRY_SECONDS
            else:
                if session.save(db, client) and renewal_due:
                    log_event("INFO", "Logika", "Сесію продовжено без повторного входу")
                session.note_success(db)
                return _SESSION_CHECK_SECONDS if client.access_expiry() else _LEGACY_SESSION_PROBE_SECONDS


async def maybe_sync_schedule_daily() -> bool:
    """Періодично (щонайменше раз на добу) оновлює реальні дати уроків із Logika без входу в браузер."""
    global _last_daily_sync_attempt_monotonic
    from routers.parents_report import KYIV_TZ, _parse_iso_datetime

    now_mono = time_module.monotonic()
    if _last_daily_sync_attempt_monotonic and (now_mono - _last_daily_sync_attempt_monotonic) < _DAILY_SCHEDULE_SYNC_RETRY_SECONDS:
        return False

    with SessionLocal() as db:
        settings = db.query(LogikaSettings).first()
        if not settings or not settings.auto_sync_enabled:
            return False
        if not all((settings.login, settings.password, settings.access_token)):
            return False

        now_kyiv = datetime.now(KYIV_TZ)
        last_sync_dt = _parse_iso_datetime(settings.last_sync_at) if settings.last_sync_at else None
        needs_sync = (
            last_sync_dt is None
            or last_sync_dt.date() < now_kyiv.date()
            or (now_kyiv - last_sync_dt).total_seconds() >= _DAILY_SCHEDULE_SYNC_INTERVAL_SECONDS
        )
        if not needs_sync:
            return False

        # Не синхронізуємо під час активного або найближчого уроку, щоб не створювати зайвих запитів
        if find_active_or_imminent_lesson(db) is not None:
            return False

        _last_daily_sync_attempt_monotonic = now_mono
        try:
            await sync_schedule(db=db)
            log_event("INFO", "Logika", "Щоденна автосинхронізація розкладу (дат) Logika завершена")
            return True
        except HTTPException as error:
            if error.status_code != 401:
                log_event("WARNING", "Logika", f"Щоденна синхронізація розкладу не вдалася: {error.detail}")
            return False
        except Exception as error:
            log_event("WARNING", "Logika", f"Щоденна синхронізація розкладу не вдалася ({type(error).__name__})")
            return False


async def maintain_session_periodically():
    while True:
        try:
            delay = await maintain_session()
        except Exception as error:
            log_event("WARNING", "Logika", f"Перевірку сесії буде повторено ({type(error).__name__})")
            delay = _SESSION_RETRY_SECONDS
        try:
            await maybe_sync_schedule_daily()
        except Exception as error:
            log_event("WARNING", "Logika", f"Перевірку щоденної синхронізації буде повторено ({type(error).__name__})")
        await asyncio.sleep(delay)


@router.get("/settings")
def get_settings(db: Session = Depends(get_db)):
    settings = get_or_create_logika_settings(db)
    is_configured = bool(settings.login and settings.password)
    has_active_token = bool(settings.access_token)
    standby_mode = bool(is_configured and not has_active_token)
    return {
        "is_configured": is_configured,
        "login": settings.login or "",
        "teacher_name": settings.teacher_name or "",
        "teacher_id": settings.teacher_id,
        "auto_sync_enabled": bool(settings.auto_sync_enabled),
        "auto_fetch_absents": bool(settings.auto_fetch_absents),
        "last_sync_at": settings.last_sync_at,
        "last_sync_count": settings.last_sync_count,
        "last_error": settings.last_error,
        "has_active_token": has_active_token,
        "reconnect_required": standby_mode,
        "standby_mode": standby_mode,
        "background_login_cooldown_minutes": BACKGROUND_LOGIN_COOLDOWN_SECONDS // 60,
    }


@router.post("/login")
async def login_logika(payload: LoginRequest, db: Session = Depends(get_db)):
    async with _sync_lock, credential_lock:
        return await _finish_explicit_login(_login_logika, payload, db)


@router.post("/reconnect")
async def reconnect_logika(db: Session = Depends(get_db)):
    """Відновлює підключення за збереженими обліковими даними в один клік без повторного введення пароля."""
    async with _sync_lock, credential_lock:
        return await _finish_explicit_login(_reconnect_logika, db)


async def _finish_explicit_login(func, *args):
    worker = asyncio.create_task(asyncio.to_thread(func, *args))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        # Тримаємо обидва блокування, доки запущений явний вхід завершує роботу з сервером.
        while not worker.done():
            try:
                await asyncio.shield(worker)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not worker.cancelled():
            worker.exception()
        raise


def _complete_explicit_auth(settings: LogikaSettings, login_str: str, password_str: str, db: Session):
    """Виконує явну авторизацію через LogikaClient та зберігає токени в базі."""
    same_login = bool(settings.login and settings.login.casefold() == login_str.casefold())
    client = LogikaClient(login=login_str, password=password_str)

    try:
        client.authenticate()
    except LogikaAuthError as err:
        settings.last_error = str(err)
        db.commit()
        raise HTTPException(status_code=401, detail=str(err))
    except Exception as err:
        detail = "Не вдалося завершити вхід у Logika. Спробуйте ще раз."
        settings.last_error = detail
        db.commit()
        log_event("ERROR", "Logika", f"Помилка входу ({type(err).__name__})")
        raise HTTPException(status_code=500, detail=detail) from None

    # Якщо поточний розклад порожній, для того самого логіна зберігаємо відоме ім'я й ID викладача.
    teacher_name = settings.teacher_name if same_login else None
    teacher_id = settings.teacher_id if same_login else None
    try:
        sched = client.get_schedule(page=0, size=5)
        if sched:
            teacher = sched[0].get("teacher") or {}
            teacher_name = teacher.get("value") or teacher_name
            teacher_id = teacher.get("key") or teacher_id
    except LogikaSessionExpired as error:
        raise HTTPException(status_code=401, detail=str(error)) from None
    except Exception as error:
        log_event("WARNING", "Logika", f"Не вдалося уточнити викладача ({type(error).__name__})")

    settings.login = login_str
    settings.password = password_str
    settings.access_token = client.access_token
    settings.refresh_token = client.refresh_token
    settings.xsrf_token = client.xsrf_token
    settings.token_expires_at = client.token_expires_at
    settings.teacher_name = teacher_name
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


def _login_logika(payload: LoginRequest, db: Session):
    login_str = payload.login.strip()
    password_str = payload.password.strip()
    if not login_str or not password_str:
        raise HTTPException(status_code=400, detail="Введіть логін та пароль")

    settings = get_or_create_logika_settings(db)
    # Якщо цей самий акаунт із тим самим паролем уже має активну сесію — не робимо зайвий вхід.
    if (settings.login and settings.login.casefold() == login_str.casefold()
            and settings.password == password_str and settings.access_token):
        return {
            "success": True,
            "message": "Цей акаунт Logika вже підключено",
            "teacher_name": settings.teacher_name or login_str,
            "teacher_id": settings.teacher_id,
        }
    return _complete_explicit_auth(settings, login_str, password_str, db)


def _reconnect_logika(db: Session):
    settings = get_or_create_logika_settings(db)
    if not settings.login or not settings.password:
        raise HTTPException(status_code=400, detail="Акаунт Logika не налаштований")
    if settings.access_token:
        return {
            "success": True,
            "message": "Logika вже підключено",
            "teacher_name": settings.teacher_name or settings.login,
            "teacher_id": settings.teacher_id,
        }
    return _complete_explicit_auth(settings, settings.login.strip(), settings.password.strip(), db)


async def try_startup_recovery(db: Session) -> bool:
    """Автономно відновлює сесію Logika при старті, лише якщо зараз не триває і не починається урок."""
    active_lesson = find_active_or_imminent_lesson(db)
    if active_lesson is not None:
        startup_state.set(
            "logika",
            "skipped",
            "Автономне очікування: зараз триває урок, доступ відновиться після заняття",
        )
        log_event(
            "INFO",
            "Logika",
            f"Старт: відкладено авто-відновлення сесії, щоб не переривати урок «{active_lesson.group_name}» у браузері",
        )
        return False

    async with _sync_lock, credential_lock:
        settings = db.query(LogikaSettings).first()
        if not settings or not settings.login or not settings.password:
            return False
        db.refresh(settings)
        if settings.access_token:
            return True

        session = LogikaSession(settings)
        if not session.reserve_background_login(db):
            startup_state.set("logika", "skipped", LOGIKA_STANDBY_MESSAGE, since_success=session._status_successes)
            log_event("INFO", "Logika", "Старт: авто-відновлення сесії відкладено через захисний інтервал")
            return False

        startup_state.set("logika", "running", "Відновлюємо підключення до Logika…")
        client = LogikaClient(login=session.login, password=session.password)
        try:
            await session.request(db, client, client.authenticate)
        except asyncio.CancelledError:
            raise
        except LogikaAuthError as error:
            db.query(LogikaSettings).filter_by(
                id=session.id, login=session.login, password=session.password
            ).update({"last_error": str(error), "updated_at": datetime.now().isoformat()}, synchronize_session=False)
            db.commit()
            startup_state.fail("logika", f"Logika: {error}", since_success=session._status_successes)
            log_event("WARNING", "Logika", f"Авто-відновлення при старті не вдалося: {error}")
            return False
        except Exception as error:
            session.note_failure(db)
            log_event(
                "WARNING",
                "Logika",
                f"Авто-відновлення при старті не вдалося ({type(error).__name__}); "
                f"наступна спроба не раніше ніж за {BACKGROUND_LOGIN_COOLDOWN_SECONDS // 60} хв",
            )
            return False
        finally:
            client.login_user = client.password = None

        if not client.access_token or not session.save(db, client, recovered=True):
            return False
        session.note_success(db, "Logika підключено")
        log_event("INFO", "Logika", "Відновлено підключення до Logika під час запуску програми")
        return True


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
    async with _sync_lock, credential_lock:
        return _disconnect_logika(db)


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
    settings.last_background_login_at = None
    settings.updated_at = datetime.now().isoformat()
    db.commit()
    startup_state.set("logika", "skipped", "Logika не підключена")
    log_event("INFO", "Logika", "Акаунт Logika відключено")
    return {"success": True, "message": "Акаунт Logika відключено"}


def save_group_logika_slots(
    db: Session,
    lesson: ParentReportLesson,
    dated_lessons: list[tuple[dict[str, Any], datetime]],
    *,
    today=None,
) -> int:
    """Зберігає актуальні дати занять групи з платформи Logika у вікні [-14..+60] днів."""
    from routers.parents_report import KYIV_TZ, _parse_iso_datetime

    if not lesson or not lesson.id or not lesson.logika_group_id:
        return 0

    base_today = today or datetime.now(KYIV_TZ).date()
    window_start = base_today - timedelta(days=_LOGIKA_SLOT_PAST_DAYS)
    window_end = base_today + timedelta(days=_LOGIKA_SLOT_FUTURE_DAYS)
    synced_now = datetime.now().isoformat()

    existing_slots = db.query(ParentReportLogikaSlot).filter(
        ParentReportLogikaSlot.lesson_id == lesson.id
    ).all()
    for existing_slot in existing_slots:
        db.delete(existing_slot)
    db.flush()

    seen_schedule_ids: set[int] = set()
    saved_count = 0
    for item, raw_start in dated_lessons:
        start_dt = raw_start.astimezone(KYIV_TZ) if raw_start.tzinfo else raw_start.replace(tzinfo=KYIV_TZ)
        slot_date = start_dt.date()
        if slot_date < window_start or slot_date > window_end:
            continue
        try:
            schedule_id = int(item.get("id"))
        except (TypeError, ValueError):
            continue
        if schedule_id in seen_schedule_ids:
            continue
        seen_schedule_ids.add(schedule_id)

        raw_duration = item.get("duration")
        duration_sec = int(raw_duration) if isinstance(raw_duration, (int, float)) and raw_duration > 0 else (lesson.duration_minutes or 90) * 60
        raw_end = _parse_iso_datetime(item.get("end"))
        if raw_end:
            end_dt = raw_end.astimezone(KYIV_TZ) if raw_end.tzinfo else raw_end.replace(tzinfo=KYIV_TZ)
            if end_dt <= start_dt:
                end_dt = start_dt + timedelta(seconds=duration_sec)
        else:
            end_dt = start_dt + timedelta(seconds=duration_sec)
        duration_min = max(15, int(round((end_dt - start_dt).total_seconds() / 60)))

        raw_title = (item.get("lesson", {}).get("value") or "").strip()
        code = _extract_lesson_code(raw_title)

        db.add(ParentReportLogikaSlot(
            lesson_id=lesson.id,
            logika_group_id=int(lesson.logika_group_id),
            logika_schedule_id=schedule_id,
            lesson_date=slot_date.isoformat(),
            start_at=start_dt.isoformat(),
            end_at=end_dt.isoformat(),
            duration_minutes=duration_min,
            lesson_code=code,
            lesson_title=raw_title,
            synced_at=synced_now,
        ))
        saved_count += 1
    return saved_count


@router.post("/sync-schedule")
async def sync_schedule(db: Session = Depends(get_db)):
    async with _sync_lock, credential_lock:
        return await _sync_schedule(db)


async def _sync_schedule(db: Session):
    from routers.parents_report import KYIV_TZ, _parse_iso_datetime

    settings = get_or_create_logika_settings(db)
    db.refresh(settings)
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
                save_group_logika_slots(db, existing, dated_lessons, today=today)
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
                db.flush()
                save_group_logika_slots(db, new_lesson, dated_lessons, today=today)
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
    except LogikaSessionExpired as error:
        db.rollback()
        raise _reject_session(db, session, client, error) from None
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
async def fetch_absents_for_lesson(
    lesson_id: int,
    db: Session = Depends(get_db),
    lesson_date: Optional[str] = None,
):
    async with _sync_lock, credential_lock:
        return await _fetch_absents_for_lesson(lesson_id, db, lesson_date=lesson_date)


async def _fetch_absents_for_lesson(lesson_id: int, db: Session, lesson_date: Optional[str] = None):
    lesson = db.query(ParentReportLesson).filter(ParentReportLesson.id == lesson_id).first()
    if not lesson:
        raise HTTPException(status_code=404, detail="Урок не знайдено")
    if not lesson.logika_group_id or (not lesson.logika_schedule_id and not lesson_date):
        raise HTTPException(status_code=400, detail="Урок не прив'язаний до розкладу Logika")

    settings = get_or_create_logika_settings(db)
    db.refresh(settings)
    client = get_authenticated_client(settings)
    session = LogikaSession(settings)

    try:
        from routers.parents_report import _parse_iso_datetime
        group_schedule = await session.request(db, client, client.get_group_schedule, lesson.logika_group_id)

        # Попутно оновлюємо збережені дати цієї групи з платформи Logika
        dated_all = []
        for item in group_schedule:
            s = _parse_iso_datetime(item.get("start"))
            st = str(item.get("lessonStatus") or item.get("status") or "").upper()
            if not s or not item.get("id") or item.get("deleted") or st in {"CANCEL", "CANCELED", "CANCELLED", "DELETED"}:
                continue
            if str((item.get("group") or {}).get("key")) != str(lesson.logika_group_id):
                continue
            if settings.teacher_id and str((item.get("teacher") or {}).get("key")) != str(settings.teacher_id):
                continue
            dated_all.append((item, s))
        if dated_all:
            dated_all.sort(key=lambda pair: pair[1])
            save_group_logika_slots(db, lesson, dated_all)

        target_item = None
        target_start = None
        if lesson_date:
            date_matches = [(item, s) for item, s in dated_all if s.date().isoformat() == lesson_date]
            if len(date_matches) == 1:
                target_item, target_start = date_matches[0]
        if target_item is None:
            targets = [item for item in group_schedule
                       if str(item.get('id')) == str(lesson.logika_schedule_id)
                       and str((item.get('group') or {}).get('key')) == str(lesson.logika_group_id)]
            if len(targets) == 1:
                target_item = targets[0]
                target_start = _parse_iso_datetime(target_item.get('start'))

        if not target_item or not target_start:
            raise ValueError('Не вдалося визначити дату заняття для перевірки складу групи')
        target_schedule_id = target_item.get('id')
        absents = await session.request(db, client, client.get_absent_students, target_schedule_id,
            group_id=lesson.logika_group_id, lesson_date=target_start.date())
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
    except LogikaSessionExpired as error:
        db.rollback()
        raise _reject_session(db, session, client, error) from None
    except Exception as e:
        db.rollback()
        session.save(db, client)
        session.note_failure(db)
        log_event("ERROR", "Logika", f"Помилка отримання відсутніх для уроку {lesson_id}: {e}")
        raise HTTPException(status_code=500, detail=f"Помилка журналу Logika: {e}")


@router.post("/live-absents/{lesson_id}")
async def fetch_live_absents_for_lesson(
    lesson_id: int,
    db: Session = Depends(get_db),
    lesson_date: Optional[str] = None,
):
    """Оперативно перевіряє, хто з учнів зараз відсутній на поточному уроці (без зміни бази для автозвітів)."""
    async with _sync_lock, credential_lock:
        return await _fetch_live_absents_for_lesson(lesson_id, db, lesson_date=lesson_date)


async def _fetch_live_absents_for_lesson(
    lesson_id: int,
    db: Session,
    lesson_date: Optional[str] = None,
    _retried_reauth: bool = False,
):
    lesson = db.query(ParentReportLesson).filter(ParentReportLesson.id == lesson_id).first()
    if not lesson:
        raise HTTPException(status_code=404, detail="Урок не знайдено")
    if not lesson.logika_group_id:
        raise HTTPException(status_code=400, detail="Урок не прив'язаний до групи Logika")

    settings = get_or_create_logika_settings(db)
    db.refresh(settings)
    if not settings.login or not settings.password:
        raise HTTPException(status_code=400, detail="Акаунт Logika не налаштований")

    # Якщо сесія зараз порожня (наприклад, зайнята браузером) — за явним кліком користувача відновлюємо її самі
    if not settings.access_token:
        log_event("INFO", "Logika", f"Оперативна перевірка відсутніх для '{lesson.group_name}': відновлюємо сесію Logika")
        await _finish_explicit_login(
            _complete_explicit_auth,
            settings,
            settings.login.strip(),
            settings.password.strip(),
            db,
        )
        db.refresh(settings)
        _retried_reauth = True

    client = get_authenticated_client(settings)
    session = LogikaSession(settings)

    try:
        from routers.parents_report import KYIV_TZ, _parse_iso_datetime
        group_schedule = await session.request(db, client, client.get_group_schedule, lesson.logika_group_id)

        dated_all = []
        for item in group_schedule:
            s = _parse_iso_datetime(item.get("start"))
            st = str(item.get("lessonStatus") or item.get("status") or "").upper()
            if not s or not item.get("id") or item.get("deleted") or st in {"CANCEL", "CANCELED", "CANCELLED", "DELETED"}:
                continue
            if str((item.get("group") or {}).get("key")) != str(lesson.logika_group_id):
                continue
            if settings.teacher_id and str((item.get("teacher") or {}).get("key")) != str(settings.teacher_id):
                continue
            dated_all.append((item, s))
        if dated_all:
            dated_all.sort(key=lambda pair: pair[1])
            save_group_logika_slots(db, lesson, dated_all)

        requested_date = lesson_date or datetime.now(KYIV_TZ).date().isoformat()
        target_item = None
        target_start = None
        date_matches = [(item, s) for item, s in dated_all if s.date().isoformat() == requested_date]
        if len(date_matches) == 1:
            target_item, target_start = date_matches[0]
        elif len(date_matches) > 1:
            # Якщо в один день два уроки — беремо найближчий до поточного часу
            now_kyiv = datetime.now(KYIV_TZ)
            target_item, target_start = min(
                date_matches,
                key=lambda pair: abs((pair[1].astimezone(KYIV_TZ) - now_kyiv).total_seconds()),
            )

        if target_item is None and lesson.logika_schedule_id:
            targets = [
                item for item in group_schedule
                if str(item.get("id")) == str(lesson.logika_schedule_id)
                and str((item.get("group") or {}).get("key")) == str(lesson.logika_group_id)
            ]
            if len(targets) == 1:
                target_item = targets[0]
                target_start = _parse_iso_datetime(target_item.get("start"))

        if not target_item or not target_start:
            raise ValueError("Не вдалося знайти сьогоднішній урок цієї групи на платформі Logika")

        summary = await session.request(
            db,
            client,
            client.get_live_attendance,
            target_item.get("id"),
            group_id=lesson.logika_group_id,
            lesson_date=target_start.date(),
        )
        session.save(db, client)
        db.commit()
        session.note_success(db)

        absent_list = summary["absent"]
        present_list = summary["present"]
        message = f"Зараз відсутні: {', '.join(absent_list)}" if absent_list else ""
        return {
            "success": True,
            "lesson_id": lesson.id,
            "group_name": lesson.group_name,
            "lesson_date": target_start.date().isoformat(),
            "total_count": summary["total"],
            "present_count": len(present_list),
            "absent_count": len(absent_list),
            "present": present_list,
            "absent": absent_list,
            "all_present": len(absent_list) == 0,
            "message": message,
        }
    except LogikaSessionExpired as error:
        db.rollback()
        session.save(db, client, rejected=True)
        if not _retried_reauth and settings.login and settings.password:
            log_event("INFO", "Logika", f"Сесію зайнято браузером — перепідключаємося для перевірки відсутніх '{lesson.group_name}'")
            db.refresh(settings)
            await _finish_explicit_login(
                _complete_explicit_auth,
                settings,
                settings.login.strip(),
                settings.password.strip(),
                db,
            )
            return await _fetch_live_absents_for_lesson(
                lesson_id,
                db,
                lesson_date=lesson_date,
                _retried_reauth=True,
            )
        raise _reject_session(db, session, client, error) from None
    except HTTPException:
        db.rollback()
        raise
    except Exception as e:
        db.rollback()
        session.save(db, client)
        session.note_failure(db)
        log_event("ERROR", "Logika", f"Помилка оперативної перевірки відсутніх для уроку {lesson_id}: {e}")
        raise HTTPException(status_code=500, detail=f"Не вдалося перевірити відсутніх: {e}")
