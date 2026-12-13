"""Збереження й автономне відновлення сесії Logika без гонок і зайвих входів."""
import asyncio
from datetime import datetime, time as dt_time, timedelta
from time import time

from sqlalchemy.exc import SQLAlchemyError

from logika_client import LOGIKA_RECONNECT_MESSAGE, LOGIKA_STANDBY_MESSAGE
from models import LogikaSettings, ParentReportLesson, ParentReportSettings
from startup_state import startup_state


TOKEN_FIELDS = ("access_token", "refresh_token", "xsrf_token")
# Мінімальний інтервал між автоматичними фоновими входами (45 хв):
# не викидає викладача щохвилини, але встигає для сусідніх уроків від 45 хв.
BACKGROUND_LOGIN_COOLDOWN_SECONDS = 45 * 60
STARTUP_LESSON_LEAD_MINUTES = 15
credential_lock = asyncio.Lock()


def find_active_or_imminent_lesson(db, now: datetime | None = None, lead_minutes: int = STARTUP_LESSON_LEAD_MINUTES):
    """Повертає урок із локального розкладу, який триває зараз або почнеться протягом lead_minutes."""
    from routers import parents_report

    current_now = now or parents_report.datetime.now(parents_report.KYIV_TZ)
    if current_now.tzinfo is None:
        current_now = current_now.replace(tzinfo=parents_report.KYIV_TZ)
    else:
        current_now = current_now.astimezone(parents_report.KYIV_TZ)

    try:
        lessons = db.query(ParentReportLesson).filter(
            (ParentReportLesson.is_paused.is_(None)) | (ParentReportLesson.is_paused == 0)
        ).all()
        report_settings = db.query(ParentReportSettings).first()
    except SQLAlchemyError:
        return None

    default_duration = (
        report_settings.default_duration_minutes
        if report_settings and report_settings.default_duration_minutes
        else parents_report.DEFAULT_DURATION_MINUTES
    )
    lead = timedelta(minutes=max(0, int(lead_minutes)))

    for lesson in lessons:
        duration = lesson.duration_minutes or default_duration
        postponed_start = parents_report._parse_iso_datetime(getattr(lesson, "postponed_start_at", None))
        slots = []
        cached_logika_slots = parents_report._logika_slots_for_lesson(db, lesson)
        if cached_logika_slots:
            for item_slot in cached_logika_slots:
                s_dt = parents_report._parse_iso_datetime(item_slot.start_at)
                if not s_dt:
                    continue
                e_dt = parents_report._parse_iso_datetime(item_slot.end_at) or (
                    s_dt + timedelta(minutes=item_slot.duration_minutes or duration)
                )
                slots.append((s_dt, e_dt, s_dt.date()))
            if postponed_start:
                slots.append((postponed_start, postponed_start + timedelta(minutes=duration), postponed_start.date()))
        elif postponed_start:
            slots.append((postponed_start, postponed_start + timedelta(minutes=duration), postponed_start.date()))
        else:
            day = parents_report._normalize_day(lesson.day or "")
            weekday = parents_report.WEEKDAY_MAP.get(day)
            if weekday is None:
                continue
            start_time = parents_report._normalize_time(lesson.start_time or "")
            try:
                hour, minute = [int(part) for part in start_time.split(":", 1)]
            except Exception:
                continue
            today = current_now.date()
            days_ago = (today.weekday() - weekday) % 7
            lesson_date = today - timedelta(days=days_ago)
            start_dt = datetime.combine(lesson_date, dt_time(hour, minute), tzinfo=parents_report.KYIV_TZ)
            slots.append((start_dt, start_dt + timedelta(minutes=duration), lesson_date))
            next_start = start_dt + timedelta(days=7)
            slots.append((next_start, next_start + timedelta(minutes=duration), next_start.date()))

        for start_dt, end_dt, slot_date in slots:
            if parents_report._lesson_date_is_closed(lesson, slot_date):
                continue
            if start_dt - lead <= current_now <= end_dt:
                return lesson
    return None


class LogikaSession:
    def __init__(self, settings: LogikaSettings):
        self.id = settings.id
        self.login = settings.login
        self.password = settings.password
        self.tokens = {name: getattr(settings, name) for name in TOKEN_FIELDS}
        self.expiry = settings.token_expires_at
        self._status_successes = startup_state.success_count("logika")

    def _current(self, db):
        return db.query(LogikaSettings).filter_by(
            id=self.id, login=self.login, password=self.password, **self.tokens)

    def reserve_background_login(self, db, *, cooldown_seconds: int = BACKGROUND_LOGIN_COOLDOWN_SECONDS) -> bool:
        """Атомарно резервує одну спробу фонового входу, щоб не спамити авторизацією."""
        if not self.login or not self.password or self.tokens["access_token"] is not None:
            return False
        now = int(time())
        last = LogikaSettings.last_background_login_at
        changed = self._current(db).filter(last.is_(None) | (last <= now - cooldown_seconds)).update(
            {"last_background_login_at": now}, synchronize_session=False)
        # Фіксуємо час спроби до запуску браузера — навіть якщо вхід не вдасться або програму закриють.
        db.commit()
        return bool(changed)

    def note_success(self, db, message="Logika підключено, дані доступні"):
        # Публікуємо успіх лише якщо користувач не змінив і не відключив акаунт.
        if self.tokens["access_token"] and db.query(self._current(db).exists()).scalar():
            self._status_successes = startup_state.set("logika", "done", message)

    def note_failure(self, db):
        if db.query(self._current(db).exists()).scalar():
            startup_state.fail("logika", "Logika: не вдалося оновити. Збережені дані доступні; деталі в журналі",
                               since_success=self._status_successes)

    async def request(self, db, client, method, *args, **kwargs):
        worker = asyncio.create_task(asyncio.to_thread(method, *args, **kwargs))
        try:
            return await asyncio.shield(worker)
        except asyncio.CancelledError:
            client.cancel()
            # Тримаємо блокування Logika, доки потік мережевого запиту чи браузера не зупиниться.
            while True:
                try:
                    await asyncio.shield(worker)
                    break
                except asyncio.CancelledError:
                    if worker.cancelled():
                        break
                except Exception:
                    break
            db.rollback()
            self.save(db, client)
            raise

    def save(self, db, client, *, rejected=False, recovered=False) -> bool:
        tokens = ({name: None for name in TOKEN_FIELDS} if rejected else
                  {name: getattr(client, name) for name in TOKEN_FIELDS})
        expires = getattr(client, "token_expires_at", None)
        expires = expires if isinstance(expires, str) and not rejected else None
        if self.tokens == tokens and self.expiry == expires and not recovered:
            return False
        updates = {**tokens, "token_expires_at": expires,
                   "updated_at": datetime.now().isoformat()}
        if rejected:
            updates["last_error"] = LOGIKA_RECONNECT_MESSAGE
        elif recovered:
            updates["last_error"] = None
        # Запит, що вже виконувався, не може перетерти новіший ручний вхід чи вихід.
        changed = self._current(db).update(updates, synchronize_session=False)
        db.commit()
        if changed:
            self.tokens = tokens
            self.expiry = expires
            if rejected:
                # Переводимо статус у спокійний режим очікування, а не критичну помилку.
                startup_state.set("logika", "skipped", LOGIKA_STANDBY_MESSAGE,
                                  since_success=self._status_successes)
        return bool(changed)
