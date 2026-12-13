import asyncio
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "backend"))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from database import Base  # noqa: E402
from models import (  # noqa: E402
    Group,
    LogikaSettings,
    ParentReportLesson,
    ParentReportLogikaSlot,
    ParentReportSettings,
)
from routers import dashboard, logika, parents_report  # noqa: E402
from services.logika_session import find_active_or_imminent_lesson  # noqa: E402


class LogikaScheduleDatesTests(unittest.TestCase):
    """Тести синхронізації реальних дат уроків із Logika (включно з 2+ уроками на тиждень)."""

    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp_dir.name, "test_logika_dates.db")
        self.engine = create_engine(
            f"sqlite:///{self.db_path}",
            connect_args={"check_same_thread": False},
        )
        Base.metadata.create_all(bind=self.engine)
        self.Session = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        self.db = self.Session()
        logika._last_daily_sync_attempt_monotonic = 0.0

    def tearDown(self):
        self.db.close()
        self.engine.dispose()
        self.tmp_dir.cleanup()

    def _seed_group_and_settings(self):
        tg = Group(name="Пайтон старт Батьки", telegram_id="-100999111")
        self.db.add(tg)
        self.db.add(LogikaSettings(
            login="teacher@logika.ua",
            password="secret",
            access_token="tok-1",
            refresh_token="ref-1",
            xsrf_token="xsrf-1",
            teacher_id=77,
            teacher_name="Викладач",
            auto_sync_enabled=1,
            auto_fetch_absents=1,
        ))
        self.db.add(ParentReportSettings(
            auto_reports_enabled=1,
            report_delay_minutes=10,
            default_duration_minutes=90,
            google_ai_api_key="test-key",
        ))
        self.db.commit()
        return tg

    def test_sync_schedule_saves_two_lessons_same_week_and_second_becomes_pending(self):
        """Якщо в тиждень 2 уроки (Пн + відпрацювання в Ср), після звіту за Пн урок у Ср стає pending."""
        tg = self._seed_group_and_settings()
        # Імітуємо середу 19:30: понеділковий урок (07.12) вже закритий, а додатковий у середу (09.12 16:00-17:30) завершився
        now_kyiv = datetime(2026, 12, 9, 19, 30, tzinfo=parents_report.KYIV_TZ)
        monday_start = datetime(2026, 12, 7, 18, 0, tzinfo=parents_report.KYIV_TZ)
        wednesday_start = datetime(2026, 12, 9, 16, 0, tzinfo=parents_report.KYIV_TZ)
        next_monday_start = datetime(2026, 12, 14, 18, 0, tzinfo=parents_report.KYIV_TZ)

        lesson = ParentReportLesson(
            group_name="Пайтон старт",
            telegram_group_id=tg.id,
            day="Пн",
            start_time="18:00",
            course="Python Start",
            lesson_code="М2У3",
            duration_minutes=90,
            last_report_date="07.12.2026",
            logika_group_id=501,
            logika_schedule_id=1001,
        )
        self.db.add(lesson)
        self.db.commit()

        fake_group_schedule = [
            {
                "id": 1001,
                "start": monday_start.isoformat(),
                "duration": 5400,
                "group": {"key": 501, "value": "Пайтон старт"},
                "teacher": {"key": 77, "value": "Викладач"},
                "lesson": {"value": "М2У3. Умовні оператори"},
                "groupStatus": "ACTIVE",
                "contentType": "GROUP",
            },
            {
                "id": 1002,
                "start": wednesday_start.isoformat(),
                "duration": 5400,
                "group": {"key": 501, "value": "Пайтон старт"},
                "teacher": {"key": 77, "value": "Викладач"},
                "lesson": {"value": "М2У4. Цикли (відпрацювання)"},
                "groupStatus": "ACTIVE",
                "contentType": "GROUP",
            },
            {
                "id": 1003,
                "start": next_monday_start.isoformat(),
                "duration": 5400,
                "group": {"key": 501, "value": "Пайтон старт"},
                "teacher": {"key": 77, "value": "Викладач"},
                "lesson": {"value": "М2У5. Списки"},
                "groupStatus": "ACTIVE",
                "contentType": "GROUP",
            },
        ]

        class FakeClient:
            access_token = "tok-1"
            refresh_token = "ref-1"
            xsrf_token = "xsrf-1"
            token_expires_at = None

            def get_schedule(self, **kwargs):
                return fake_group_schedule

            def get_group_schedule(self, group_id):
                return fake_group_schedule

        with patch.object(logika, "get_authenticated_client", return_value=FakeClient()), \
                patch.object(parents_report, "_today_kyiv", return_value=now_kyiv.date()), \
                patch.object(logika, "datetime") as mock_dt:
            mock_dt.now.return_value = now_kyiv
            mock_dt.fromisoformat = datetime.fromisoformat
            asyncio.run(logika._sync_schedule(self.db))

        slots = self.db.query(ParentReportLogikaSlot).filter_by(lesson_id=lesson.id).order_by(ParentReportLogikaSlot.start_at).all()
        self.assertEqual([s.logika_schedule_id for s in slots], [1001, 1002, 1003])
        self.assertEqual([s.lesson_date for s in slots], ["2026-12-07", "2026-12-09", "2026-12-14"])

        settings = self.db.query(ParentReportSettings).first()
        pending = parents_report._pending_items_for_lesson(
            self.db, lesson, settings, now=now_kyiv, include_report_delay=True
        )
        # Понеділок закритий (07.12), наступний понеділок у майбутньому (14.12), а середа (09.12) очікує звіт!
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["lesson_run_date"], "2026-12-09")
        self.assertEqual(pending[0]["logika_schedule_id"], 1002)
        self.assertEqual(pending[0]["lesson_code"], "М2У4")

        # Перевіряємо також _next_lesson_start_after_report — після 07.12 наступний урок 09.12 (а не 14.12!)
        mon_ctx = parents_report._slot_to_schedule_context(slots[0], settings)
        next_dt = parents_report._next_lesson_start_after_report(lesson, mon_ctx, db=self.db)
        self.assertEqual(next_dt.date().isoformat(), "2026-12-09")

    def test_vacation_week_without_slot_is_not_marked_pending(self):
        """Під час канікул (коли в Logika немає заняття на цьому тижні) звіт не вимагається."""
        tg = self._seed_group_and_settings()
        # Понеділок 14.12, але цього тижня канікули: слоти є лише 07.12 (закритий) і 21.12 (майбутній)
        now_kyiv = datetime(2026, 12, 14, 21, 0, tzinfo=parents_report.KYIV_TZ)
        lesson = ParentReportLesson(
            group_name="Пайтон старт",
            telegram_group_id=tg.id,
            day="Пн",
            start_time="18:00",
            course="Python Start",
            duration_minutes=90,
            last_report_date="07.12.2026",
            logika_group_id=501,
        )
        self.db.add(lesson)
        self.db.flush()
        self.db.add_all([
            ParentReportLogikaSlot(
                lesson_id=lesson.id,
                logika_group_id=501,
                logika_schedule_id=2001,
                lesson_date="2026-12-07",
                start_at=datetime(2026, 12, 7, 18, 0, tzinfo=parents_report.KYIV_TZ).isoformat(),
                end_at=datetime(2026, 12, 7, 19, 30, tzinfo=parents_report.KYIV_TZ).isoformat(),
                duration_minutes=90,
                synced_at=now_kyiv.isoformat(),
            ),
            ParentReportLogikaSlot(
                lesson_id=lesson.id,
                logika_group_id=501,
                logika_schedule_id=2002,
                lesson_date="2026-12-21",
                start_at=datetime(2026, 12, 21, 18, 0, tzinfo=parents_report.KYIV_TZ).isoformat(),
                end_at=datetime(2026, 12, 21, 19, 30, tzinfo=parents_report.KYIV_TZ).isoformat(),
                duration_minutes=90,
                synced_at=now_kyiv.isoformat(),
            ),
        ])
        self.db.commit()

        settings = self.db.query(ParentReportSettings).first()
        pending = parents_report._pending_items_for_lesson(
            self.db, lesson, settings, now=now_kyiv, include_report_delay=True
        )
        self.assertEqual(pending, [])

    def test_manual_send_context_and_today_lessons_and_session_guard_use_logika_slot(self):
        """Ручна відправка, «Уроки сьогодні» та захист сесії бачать додатковий урок у середу при day='Пн'."""
        tg = self._seed_group_and_settings()
        wed_start = datetime(2026, 12, 9, 16, 0, tzinfo=parents_report.KYIV_TZ)
        wed_end = wed_start + timedelta(minutes=90)
        lesson = ParentReportLesson(
            group_name="Пайтон старт",
            telegram_group_id=tg.id,
            day="Пн",
            start_time="18:00",
            course="Python Start",
            lesson_code="М2У3",
            duration_minutes=90,
            last_report_date="07.12.2026",
            logika_group_id=501,
            logika_schedule_id=1001,
        )
        self.db.add(lesson)
        self.db.flush()
        self.db.add(ParentReportLogikaSlot(
            lesson_id=lesson.id,
            logika_group_id=501,
            logika_schedule_id=1002,
            lesson_date="2026-12-09",
            start_at=wed_start.isoformat(),
            end_at=wed_end.isoformat(),
            duration_minutes=90,
            lesson_code="М2У4",
            lesson_title="Цикли",
            synced_at=wed_start.isoformat(),
        ))
        self.db.commit()

        settings = self.db.query(ParentReportSettings).first()

        # 1. Ручний контекст на 09.12 бере саме слот середи (16:00, schedule_id=1002, код М2У4)
        manual_lesson = parents_report._manual_send_context(
            self.db, lesson, settings, lesson_date=wed_start.date()
        )
        self.assertEqual(manual_lesson.logika_schedule_id, 1002)
        self.assertEqual(manual_lesson.start_time, "16:00")
        self.assertEqual(manual_lesson.lesson_code, "М2У4")

        # 2. Захист сесії Logika бачить додатковий урок о 16:30 у середу
        during_wed = datetime(2026, 12, 9, 16, 30, tzinfo=parents_report.KYIV_TZ)
        active = find_active_or_imminent_lesson(self.db, now=during_wed)
        self.assertIsNotNone(active)
        self.assertEqual(active.id, lesson.id)

        # 3. Блок «Уроки сьогодні» на Головній бачить додатковий урок у середу
        with patch.object(dashboard, "datetime") as dash_dt:
            dash_dt.now.return_value = during_wed
            dash_dt.combine = datetime.combine
            today_items = dashboard._collect_today_lessons(self.db, settings)
        self.assertEqual(len(today_items), 1)
        self.assertEqual(today_items[0]["start_time"], "16:00")
        self.assertEqual(today_items[0]["status"], "in_progress")
        self.assertEqual(today_items[0]["lesson_code"], "М2У4")

    def test_maybe_sync_schedule_daily_runs_when_stale_and_skips_when_fresh(self):
        """Щоденна синхронізація запускається, якщо last_sync_at був учора, і пропускається, якщо вже сьогодні."""
        self._seed_group_and_settings()
        cfg = self.db.query(LogikaSettings).first()
        cfg.last_sync_at = (datetime.now(parents_report.KYIV_TZ) - timedelta(days=1)).isoformat()
        self.db.commit()

        mock_sync = AsyncMock(return_value={"success": True, "added": 0, "updated": 1, "total": 1})
        with patch.object(logika, "SessionLocal", self.Session), \
                patch.object(logika, "sync_schedule", mock_sync), \
                patch.object(logika, "find_active_or_imminent_lesson", return_value=None):
            ran = asyncio.run(logika.maybe_sync_schedule_daily())
        self.assertTrue(ran)
        mock_sync.assert_awaited_once()

        # Якщо вже синхронізували сьогодні — повторно не запускається
        logika._last_daily_sync_attempt_monotonic = 0.0
        cfg = self.db.query(LogikaSettings).first()
        cfg.last_sync_at = datetime.now(parents_report.KYIV_TZ).isoformat()
        self.db.commit()
        mock_sync.reset_mock()
        with patch.object(logika, "SessionLocal", self.Session), \
                patch.object(logika, "sync_schedule", mock_sync), \
                patch.object(logika, "find_active_or_imminent_lesson", return_value=None):
            ran_again = asyncio.run(logika.maybe_sync_schedule_daily())
        self.assertFalse(ran_again)
        mock_sync.assert_not_awaited()

    def test_live_absents_returns_formatted_message_without_mutating_lesson(self):
        """Оперативна перевірка відсутніх формує повідомлення для менеджера і не перезаписує lesson.absents."""
        from logika_client import live_lesson_attendance

        tg = self._seed_group_and_settings()
        lesson = ParentReportLesson(
            group_name="Пайтон старт",
            telegram_group_id=tg.id,
            day="Нд",
            start_time="12:00",
            course="Python Start",
            lesson_code="М2У5",
            duration_minutes=90,
            absents="Попередній звіт",
            logika_group_id=501,
            logika_schedule_id=2001,
        )
        self.db.add(lesson)
        self.db.commit()

        lesson_date = datetime(2026, 12, 13, 12, 0, tzinfo=parents_report.KYIV_TZ)
        # Перевіряємо чисту функцію підрахунку: 2 присутні, 1 ABSENT, 1 ще без відмітки, 1 відрахований
        records = [
            {"scheduleId": 2001, "studentId": {"key": 1, "value": "Іваненко Олег"}, "state": "PRESENT"},
            {"scheduleId": 2001, "studentId": {"key": 2, "value": "Петренко Анна"}, "state": "PRESENT"},
            {"scheduleId": 2001, "studentId": {"key": 3, "value": "Сидоренко Макс"}, "state": "ABSENT"},
        ]
        members = [
            {"groupId": 501, "studentId": 1, "status": {"status": "ACTIVE"}},
            {"groupId": 501, "studentId": 2, "status": {"status": "ACTIVE"}},
            {"groupId": 501, "studentId": 3, "status": {"status": "ACTIVE"}},
            {"groupId": 501, "studentId": 4, "fullName": "Коваленко Ігор", "status": {"status": "ACTIVE"}},
            {"groupId": 501, "studentId": 5, "fullName": "Вибулий Учень", "status": {"status": "EXPELLED", "statusUpdateDate": "2026-12-01T00:00:00Z"}},
        ]
        live = live_lesson_attendance(records, members, 501, lesson_date.date())
        self.assertEqual(live["total"], 4)
        self.assertEqual(live["present"], ["Іваненко Олег", "Петренко Анна"])
        self.assertEqual(live["absent"], ["Сидоренко Макс", "Коваленко Ігор"])

        # Перевіряємо сам ендпоінт _fetch_live_absents_for_lesson
        fake_client = MagicMock()
        fake_client.access_token = "tok"
        fake_client.refresh_token = "ref"
        fake_client.xsrf_token = "xsrf"
        fake_client.token_expires_at = None
        fake_client.get_group_schedule.return_value = [
            {
                "id": 2001,
                "start": lesson_date.isoformat(),
                "duration": 5400,
                "group": {"key": 501, "value": "Пайтон старт"},
                "teacher": {"key": 77},
                "lessonStatus": "PLANNED",
            }
        ]
        fake_client.get_live_attendance.return_value = live

        with patch.object(logika, "get_authenticated_client", return_value=fake_client):
            result = asyncio.run(
                logika.fetch_live_absents_for_lesson(lesson.id, self.db, lesson_date="2026-12-13")
            )

        self.assertTrue(result["success"])
        self.assertEqual(result["present_count"], 2)
        self.assertEqual(result["absent_count"], 2)
        self.assertEqual(result["total_count"], 4)
        self.assertFalse(result["all_present"])
        self.assertEqual(result["message"], "Зараз відсутні: Сидоренко Макс, Коваленко Ігор")

        # Важливо: lesson.absents для автозвіту НЕ змінився
        self.db.refresh(lesson)
        self.assertEqual(lesson.absents, "Попередній звіт")

    def test_live_absents_auto_recovers_when_session_taken_by_browser(self):
        """Якщо сесію зайнято браузером, кнопка «Відсутні» сама перепідключається й повертає результат."""
        from logika_client import LogikaSessionExpired

        tg = self._seed_group_and_settings()
        lesson = ParentReportLesson(
            group_name="Пайтон старт",
            telegram_group_id=tg.id,
            day="Нд",
            start_time="12:00",
            course="Python Start",
            lesson_code="М2У5",
            duration_minutes=90,
            logika_group_id=501,
            logika_schedule_id=2001,
        )
        self.db.add(lesson)
        self.db.commit()

        lesson_date = datetime(2026, 12, 13, 12, 0, tzinfo=parents_report.KYIV_TZ)
        expired_client = MagicMock()
        expired_client.access_token = "old"
        expired_client.refresh_token = "old_ref"
        expired_client.xsrf_token = "old_xsrf"
        expired_client.token_expires_at = None
        expired_client.get_group_schedule.side_effect = LogikaSessionExpired("browser_login")

        fresh_client = MagicMock()
        fresh_client.access_token = "new_tok"
        fresh_client.refresh_token = "new_ref"
        fresh_client.xsrf_token = "new_xsrf"
        fresh_client.token_expires_at = None
        fresh_client.get_group_schedule.return_value = [
            {
                "id": 2001,
                "start": lesson_date.isoformat(),
                "duration": 5400,
                "group": {"key": 501, "value": "Пайтон старт"},
                "teacher": {"key": 77},
                "lessonStatus": "PLANNED",
            }
        ]
        fresh_client.get_live_attendance.return_value = {
            "total": 3,
            "present": ["Іваненко Олег", "Петренко Анна"],
            "absent": ["Коваленко Ігор"],
            "excluded_count": 0,
        }

        def fake_reauth(settings, login_str, password_str, db):
            settings.access_token = "new_tok"
            settings.refresh_token = "new_ref"
            settings.xsrf_token = "new_xsrf"
            db.commit()
            return {"success": True}

        with patch.object(logika, "get_authenticated_client", side_effect=[expired_client, fresh_client]), \
                patch.object(logika, "_complete_explicit_auth", side_effect=fake_reauth) as mock_reauth:
            result = asyncio.run(
                logika.fetch_live_absents_for_lesson(lesson.id, self.db, lesson_date="2026-12-13")
            )

        mock_reauth.assert_called_once()
        self.assertTrue(result["success"])
        self.assertEqual(result["message"], "Зараз відсутні: Коваленко Ігор")


if __name__ == "__main__":
    unittest.main()
