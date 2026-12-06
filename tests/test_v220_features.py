"""Комплексні тести для нових функцій School Manager (відкладені, авторозсилки, уроки сьогодні, відпрацювання, бекап)."""
import io
import json
import os
import sys
import tempfile
import unittest
import zipfile
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BACKEND_DIR = os.path.join(ROOT_DIR, "backend")
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

import database
from database import Base, get_db
from models import AutoMessage, Category, Group, ParentReportLesson, ParentReportSettings, Template
from routers import auto_messages, dashboard, messages, parents_report, system, tasks
import task_models


class TestV220Features(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_file = os.path.join(self.tmp_dir.name, "test_v220.db")
        self.engine = create_engine(f"sqlite:///{self.db_file}", connect_args={"check_same_thread": False})
        self.SessionTesting = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        Base.metadata.create_all(bind=self.engine)

        self.app = FastAPI()
        self.app.include_router(messages.router, prefix="/api")
        self.app.include_router(auto_messages.router, prefix="/api")
        self.app.include_router(parents_report.router, prefix="/api")
        self.app.include_router(dashboard.router, prefix="/api")
        self.app.include_router(system.router, prefix="/api")
        self.app.include_router(tasks.router, prefix="/api")

        def override_get_db():
            db = self.SessionTesting()
            try:
                yield db
            finally:
                db.close()

        self.app.dependency_overrides[get_db] = override_get_db
        self.client = TestClient(self.app)

    def tearDown(self):
        self.engine.dispose()
        self.tmp_dir.cleanup()

    def _seed_groups(self):
        db = self.SessionTesting()
        try:
            cat = Category(name="Учні")
            db.add(cat)
            db.flush()
            g1 = Group(name="Пайтон старт", telegram_id="-1001001", category_id=cat.id)
            g2 = Group(name="Фронтенд", telegram_id="-1001002", category_id=cat.id)
            db.add_all([g1, g2])
            db.commit()
            db.refresh(g1)
            db.refresh(g2)
            return g1.id, g2.id
        finally:
            db.close()

    def test_extra_makeup_report_formatting_with_and_without_absents(self):
        """Перевіряє точне вставлення рядка про додаткових учнів на відпрацювання у текст звіту."""
        sample_with_absents = (
            "Доброго дня👋, шановні батьки!👨🏼👩🏻‍🦱\n\n"
            "⁉️На занятті були відсутні: Олексій Бондарчук.\n\n"
            "Прошу наступного заняття приєднатися цього студента на 30 хвилин раніше.\n\n"
            "❗️ВАЖЛИВО❗️ Якщо в учнів виникають запитання..."
        )
        updated = parents_report._apply_extra_makeup_to_report_text(
            sample_with_absents,
            "Войтенко Роман, Олексій Бондарчук, Ярина Артем, Мельченко Кирило",
            absents="Олексій Бондарчук",
        )
        lines = updated.splitlines()
        absent_idx = next(i for i, line in enumerate(lines) if "На занятті були відсутні" in line)
        self.assertEqual(
            lines[absent_idx + 1],
            "❗️також на відпрацювання запрошується: Войтенко Роман, Ярина Артем, Мельченко Кирило❗️",
        )

        # Коли відсутніх немає взагалі — додається окремий блок перед «ВАЖЛИВО»
        sample_no_absents = (
            "Доброго дня👋, шановні батьки!👨🏼👩🏻‍🦱\n\n"
            "❗️ВАЖЛИВО❗️ Якщо в учнів виникають запитання...\n\n"
            "1️⃣Тема уроку: Каскадні перевірки"
        )
        updated_no_absents = parents_report._apply_extra_makeup_to_report_text(
            sample_no_absents,
            "Войтенко Роман",
            absents="",
        )
        self.assertIn("❗️На відпрацювання запрошується: Войтенко Роман❗️", updated_no_absents)
        self.assertIn("приєднатися цього студента на 30 хвилин раніше", updated_no_absents)
        self.assertLess(
            updated_no_absents.index("На відпрацювання запрошується"),
            updated_no_absents.index("ВАЖЛИВО"),
        )

        # Перевірка об'єднання для нагадування перед наступним уроком
        merged = parents_report._merge_makeup_students("Олексій Бондарчук", "Войтенко Роман, олексій бондарчук")
        self.assertEqual(merged, "Олексій Бондарчук, Войтенко Роман")

    def test_extra_makeup_endpoint_lifecycle_and_date_scoping(self):
        """Перевіряє збереження, прив'язку до дати уроку та очищення після звіту."""
        g1_id, _ = self._seed_groups()
        today = parents_report._today_kyiv()
        day_codes = ["ПН", "ВТ", "СР", "ЧТ", "ПТ", "СБ", "НД"]

        db = self.SessionTesting()
        try:
            lesson = ParentReportLesson(
                group_name="Пайтон старт",
                telegram_group_id=g1_id,
                day=day_codes[today.weekday()],
                start_time="18:00",
                course="Python Start",
                lesson_code="M2U1",
                lesson_title="Умовні оператори",
                duration_minutes=90,
            )
            db.add(lesson)
            db.commit()
            db.refresh(lesson)
            lesson_id = lesson.id
        finally:
            db.close()

        resp = self.client.patch(
            f"/api/parents-report/schedule/{lesson_id}/extra-makeup",
            json={"extra_makeup_students": "Войтенко Роман, Ярина Артем", "lesson_date": today.isoformat()},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        data = resp.json()
        self.assertEqual(data["extra_makeup_students"], "Войтенко Роман, Ярина Артем")
        self.assertEqual(data["extra_makeup_lesson_date"], today.isoformat())

        # Інша дата (наступний тиждень) не повинна підхоплювати старий список
        db = self.SessionTesting()
        try:
            lesson = db.get(ParentReportLesson, lesson_id)
            self.assertEqual(parents_report._active_extra_makeup_students(lesson, today), "Войтенко Роман, Ярина Артем")
            self.assertEqual(parents_report._active_extra_makeup_students(lesson, today + timedelta(days=7)), "")

            # Після позначки звіту як відправленого список має очиститися
            parents_report._mark_lesson_reported(db, lesson, today, "Олексій Бондарчук")
            db.commit()
            self.assertIsNone(lesson.extra_makeup_students)
            self.assertIsNone(lesson.extra_makeup_lesson_date)
        finally:
            db.close()

    def test_dashboard_today_lessons_respects_postponed(self):
        """Перевіряє блок «Уроки сьогодні» (звичайні, перенесені на сьогодні й перенесені з сьогодні)."""
        g1_id, g2_id = self._seed_groups()
        now_kyiv = datetime.now(parents_report.KYIV_TZ)
        today = now_kyiv.date()
        day_codes = ["ПН", "ВТ", "СР", "ЧТ", "ПТ", "СБ", "НД"]
        today_day = day_codes[today.weekday()]
        other_day = day_codes[(today.weekday() + 2) % 7]

        db = self.SessionTesting()
        try:
            l_today = ParentReportLesson(
                group_name="Сьогоднішня група",
                telegram_group_id=g1_id,
                day=today_day,
                start_time="19:00",
                course="Python",
                lesson_code="M1U3",
                lesson_title="Цикли",
                duration_minutes=90,
                extra_makeup_students="Іван Петренко",
                extra_makeup_lesson_date=today.isoformat(),
            )
            l_postponed_here = ParentReportLesson(
                group_name="Перенесена на сьогодні",
                telegram_group_id=g2_id,
                day=other_day,
                start_time="15:00",
                postponed_start_at=now_kyiv.replace(hour=16, minute=0, second=0, microsecond=0).isoformat(),
                duration_minutes=60,
            )
            l_postponed_away = ParentReportLesson(
                group_name="Перенесена на інший день",
                day=today_day,
                start_time="12:00",
                postponed_start_at=(now_kyiv + timedelta(days=2)).replace(hour=12, minute=0, second=0, microsecond=0).isoformat(),
                postponed_from_date=today.isoformat(),
                duration_minutes=90,
            )
            db.add_all([l_today, l_postponed_here, l_postponed_away])
            db.commit()
        finally:
            db.close()

        resp = self.client.get("/api/dashboard/stats")
        self.assertEqual(resp.status_code, 200, resp.text)
        today_lessons = resp.json()["today_lessons"]
        names = [item["group_name"] for item in today_lessons]
        self.assertIn("Сьогоднішня група", names)
        self.assertIn("Перенесена на сьогодні", names)
        self.assertNotIn("Перенесена на інший день", names)
        first_today = next(item for item in today_lessons if item["group_name"] == "Сьогоднішня група")
        self.assertEqual(first_today["extra_makeup_students"], "Іван Петренко")
        self.assertEqual(first_today["telegram_group_id"], g1_id)

    def test_telegram_scheduled_list_update_delete(self):
        """Перевіряє єдиний список, перенесення часу та видалення відкладених повідомлень Telegram."""
        g1_id, g2_id = self._seed_groups()
        future_ts = int((datetime.now() + timedelta(hours=4)).timestamp())
        new_future = (datetime.now() + timedelta(days=2)).replace(second=0, microsecond=0)

        db = self.SessionTesting()
        try:
            am = AutoMessage(
                group_id=g1_id,
                message="Автонагадування",
                send_time="18:00",
                send_day="mon",
                repeat_count=1,
                is_active=1,
                stickers="[]",
                scheduled_message_id=555,
                scheduled_target_at=datetime.fromtimestamp(future_ts).isoformat(timespec="minutes"),
            )
            db.add(am)
            db.commit()
            am_id = am.id
        finally:
            db.close()

        class FakeMediaPhoto:
            pass
        FakeMediaPhoto.__name__ = "MessageMediaPhoto"

        class FakeClient:
            is_connected = True

            async def resolve_peer(self, chat_id):
                return f"peer:{chat_id}"

            async def invoke(self, query):
                qname = type(query).__name__
                if qname == "GetScheduledHistory":
                    if query.peer == "peer:-1001001":
                        return SimpleNamespace(messages=[
                            SimpleNamespace(id=555, date=future_ts, message="Автонагадування", media=None),
                        ])
                    return SimpleNamespace(messages=[
                        SimpleNamespace(id=777, date=future_ts + 3600, message="Фото-оголошення", media=FakeMediaPhoto()),
                    ])
                self.last_query = query
                return SimpleNamespace(updates=[])

        fake_client = FakeClient()
        with patch.object(messages.pyrogram_manager, "_is_connected", True), \
                patch.object(messages.pyrogram_manager, "_client", fake_client):
            list_resp = self.client.get("/api/messages/scheduled")
            self.assertEqual(list_resp.status_code, 200, list_resp.text)
            payload = list_resp.json()
            self.assertTrue(payload["connected"])
            self.assertEqual(len(payload["items"]), 2)
            self.assertEqual(payload["items"][0]["auto_message_id"], am_id)
            self.assertEqual(payload["items"][1]["media_type"], "photo")

            # Перенесення часу
            upd_resp = self.client.put(
                f"/api/messages/scheduled/{g1_id}/555",
                json={"schedule_date": new_future.isoformat(timespec="minutes"), "text": "Оновлений текст"},
            )
            self.assertEqual(upd_resp.status_code, 200, upd_resp.text)
            self.assertTrue(upd_resp.json()["ok"])

            # Видалення очищує зв'язок в AutoMessage
            del_resp = self.client.delete(f"/api/messages/scheduled/{g1_id}/555")
            self.assertEqual(del_resp.status_code, 200, del_resp.text)

        db = self.SessionTesting()
        try:
            am = db.get(AutoMessage, am_id)
            self.assertIsNone(am.scheduled_message_id)
            self.assertEqual(am.message, "Оновлений текст")
        finally:
            db.close()

    def test_auto_messages_bulk_and_multipart_update(self):
        """Перевіряє масове створення автоповідомлень для кількох груп і редагування з файлами/наліпками."""
        g1_id, g2_id = self._seed_groups()
        with patch.object(auto_messages, "schedule_auto_message"), \
                patch.object(auto_messages.pyrogram_manager, "_is_connected", False):
            resp = self.client.post(
                "/api/auto-messages/bulk",
                data={
                    "group_ids": json.dumps([g1_id, g2_id]),
                    "message": "Масове нагадування",
                    "send_time": "17:30",
                    "send_day": "tue",
                    "repeat_count": "2",
                    "stored_files": "[]",
                    "stickers": "[]",
                },
            )
            self.assertEqual(resp.status_code, 200, resp.text)
            body = resp.json()
            self.assertEqual(body["created_count"], 2)
            first_id = body["created"][0]["id"]

            # Оновлюємо з новим текстом і наліпкою через multipart/form-data
            upd = self.client.put(
                f"/api/auto-messages/{first_id}",
                data={
                    "message": "Оновлено з наліпкою",
                    "send_time": "18:15",
                    "send_day": "wed",
                    "repeat_count": "0",
                    "keep_file_ids": "[]",
                    "stored_files": "[]",
                    "stickers": json.dumps([{"file_id": "CAAC_test_sticker", "emoji": "🔥"}]),
                },
            )
            self.assertEqual(upd.status_code, 200, upd.text)
            updated = upd.json()
            self.assertEqual(updated["message"], "Оновлено з наліпкою")
            self.assertEqual(len(updated["stickers"]), 1)

    def test_full_zip_backup_inspect_and_restore(self):
        """Перевіряє повний .zip бекап, інспекцію, захист від битих файлів та безпечне відновлення."""
        g1_id, _ = self._seed_groups()
        runtime_dir = os.path.join(self.tmp_dir.name, "runtime")
        tpl_dir = os.path.join(runtime_dir, "template_files")
        os.makedirs(tpl_dir, exist_ok=True)
        with open(os.path.join(tpl_dir, "demo.txt"), "w", encoding="utf-8") as fh:
            fh.write("вміст вкладення")

        db = self.SessionTesting()
        try:
            db.add(Template(name="Шаблон 1", text="Привіт!", stickers="[]"))
            db.commit()
        finally:
            db.close()

        with patch.object(database, "db_path", self.db_file), \
                patch.object(database, "engine", self.engine), \
                patch.object(database, "SessionLocal", self.SessionTesting), \
                patch.object(system, "get_runtime_data_dir", return_value=runtime_dir):
            summary = self.client.get("/api/system/backup/summary")
            self.assertEqual(summary.status_code, 200, summary.text)
            self.assertEqual(summary.json()["counts"]["templates"], 1)
            self.assertEqual(summary.json()["attached_files"], 1)

            export_resp = self.client.get("/api/system/backup?format=zip")
            self.assertEqual(export_resp.status_code, 200)
            zip_bytes = export_resp.content
            with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
                names = set(zf.namelist())
                self.assertIn("school_manager.db", names)
                self.assertIn("manifest.json", names)
                self.assertIn("files/template_files/demo.txt", names)

            # Інспекція коректного архіву
            inspect_resp = self.client.post(
                "/api/system/backup/inspect",
                files={"file": ("backup.zip", zip_bytes, "application/zip")},
            )
            self.assertEqual(inspect_resp.status_code, 200, inspect_resp.text)
            self.assertEqual(inspect_resp.json()["counts"]["groups"], 2)
            self.assertEqual(inspect_resp.json()["attached_files"], 1)

            # Відхилення пошкодженого файлу
            bad_resp = self.client.post(
                "/api/system/backup/inspect",
                files={"file": ("broken.db", b"not a sqlite file", "application/octet-stream")},
            )
            self.assertEqual(bad_resp.status_code, 400)

            # Видаляємо шаблон та файл, потім відновлюємо з бекапу
            db = self.SessionTesting()
            try:
                db.query(Template).delete()
                db.commit()
            finally:
                db.close()
            os.remove(os.path.join(tpl_dir, "demo.txt"))

            restore_resp = self.client.post(
                "/api/system/restore",
                files={"file": ("backup.zip", zip_bytes, "application/zip")},
            )
            self.assertEqual(restore_resp.status_code, 200, restore_resp.text)
            self.assertTrue(restore_resp.json()["ok"])
            self.assertTrue(os.path.isfile(os.path.join(tpl_dir, "demo.txt")))
            self.assertTrue(os.path.isdir(os.path.join(runtime_dir, "backups")))

            # Перевіряємо, що шаблон повернувся у БД
            counts_after = system._count_sqlite_tables(self.db_file)
            self.assertEqual(counts_after["templates"], 1)

    def test_planner_counts_lessons_overdue_and_trash(self):
        """Перевіряє нові API задачника: лічильники вкладок, уроки в календарі, перенесення прострочених і очищення кошика."""
        g1_id, _ = self._seed_groups()
        today = parents_report._today_kyiv()
        yesterday = today - timedelta(days=1)
        day_codes = ["ПН", "ВТ", "СР", "ЧТ", "ПТ", "СБ", "НД"]

        # Додаємо урок Logika для перевірки /api/tasks/lessons
        db = self.SessionTesting()
        try:
            db.add(ParentReportLesson(
                group_name="Пайтон старт",
                telegram_group_id=g1_id,
                day=day_codes[today.weekday()],
                start_time="15:00",
                course="Python Start",
                lesson_code="M2U2",
                lesson_title="Списки",
                duration_minutes=90,
            ))
            db.commit()
        finally:
            db.close()

        # Створюємо задачі: без дати, прострочену і для видалення в кошик
        r_undated = self.client.post("/api/tasks", json={"title": "Без дати", "kind": "task"})
        self.assertEqual(r_undated.status_code, 201, r_undated.text)

        r_overdue = self.client.post("/api/tasks", json={
            "title": "Прострочена задача",
            "kind": "task",
            "date": yesterday.isoformat(),
            "end_date": yesterday.isoformat(),
        })
        self.assertEqual(r_overdue.status_code, 201, r_overdue.text)

        r_trash = self.client.post("/api/tasks", json={"title": "У кошик", "kind": "task"})
        self.assertEqual(r_trash.status_code, 201, r_trash.text)
        trash_item = r_trash.json()
        del_r = self.client.delete(f"/api/tasks/{trash_item['id']}?revision={trash_item['revision']}")
        self.assertEqual(del_r.status_code, 200)

        counts = self.client.get("/api/tasks/counts").json()
        self.assertEqual(counts["undated"], 1)
        self.assertEqual(counts["overdue"], 1)
        self.assertEqual(counts["trash"], 1)

        # Уроки Logika в діапазоні календаря
        lessons_resp = self.client.get(
            f"/api/tasks/lessons?start={today.isoformat()}&end={(today + timedelta(days=7)).isoformat()}"
        )
        self.assertEqual(lessons_resp.status_code, 200, lessons_resp.text)
        lessons_items = lessons_resp.json()["items"]
        self.assertEqual(len(lessons_items), 1)
        self.assertEqual(lessons_items[0]["group_name"], "Пайтон старт")
        self.assertEqual(lessons_items[0]["telegram_group_id"], g1_id)

        # Масове перенесення прострочених на сьогодні
        move_resp = self.client.post("/api/tasks/overdue/move-today")
        self.assertEqual(move_resp.status_code, 200, move_resp.text)
        self.assertEqual(move_resp.json()["moved_count"], 1)
        self.assertEqual(self.client.get("/api/tasks/counts").json()["overdue"], 0)

        # Очищення кошика
        empty_resp = self.client.delete("/api/tasks/trash")
        self.assertEqual(empty_resp.status_code, 200, empty_resp.text)
        self.assertEqual(empty_resp.json()["deleted_count"], 1)
        self.assertEqual(self.client.get("/api/tasks/counts").json()["trash"], 0)

    def test_planner_color_create_and_edit(self):
        """Перевіряє вибір кольору при створенні задачі/події, збереження при частковому PATCH і скидання."""
        today = parents_report._today_kyiv().isoformat()

        # Створення задачі з кольором
        create_resp = self.client.post("/api/tasks", json={
            "title": "Кольорова задача",
            "kind": "task",
            "date": today,
            "color": "#51b749",
        })
        self.assertEqual(create_resp.status_code, 201, create_resp.text)
        created = create_resp.json()
        self.assertEqual(created["color"], "#51b749")

        # Частковий PATCH без поля color не має скидати колір
        patch_keep = self.client.patch(f"/api/tasks/{created['id']}", json={
            "revision": created["revision"],
            "title": "Оновлена кольорова задача",
        })
        self.assertEqual(patch_keep.status_code, 200, patch_keep.text)
        kept = patch_keep.json()
        self.assertEqual(kept["title"], "Оновлена кольорова задача")
        self.assertEqual(kept["color"], "#51b749")

        # Зміна кольору через PATCH
        patch_change = self.client.patch(f"/api/tasks/{created['id']}", json={
            "revision": kept["revision"],
            "color": "#dc2127",
        })
        self.assertEqual(patch_change.status_code, 200, patch_change.text)
        changed = patch_change.json()
        self.assertEqual(changed["color"], "#dc2127")

        # Скидання кольору на значення за замовчуванням (null)
        patch_clear = self.client.patch(f"/api/tasks/{created['id']}", json={
            "revision": changed["revision"],
            "color": None,
        })
        self.assertEqual(patch_clear.status_code, 200, patch_clear.text)
        self.assertIsNone(patch_clear.json()["color"])

        # Створення події з некоректним hex-кольором відхиляється (422)
        bad_color = self.client.post("/api/tasks", json={
            "title": "Подія з битим кольором",
            "kind": "event",
            "date": today,
            "color": "red",
        })
        self.assertEqual(bad_color.status_code, 422)


if __name__ == "__main__":
    unittest.main()
