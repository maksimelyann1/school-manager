"""Тести для відкладених повідомлень Telegram та швидких дій із найближчими розсилками."""
from datetime import datetime, timedelta
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from database import Base, get_db
from models import AutoMessage, Group
from routers import auto_messages, messages


class MessagesAndBroadcastsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(self.engine)
        self.sessions = sessionmaker(bind=self.engine)

        with self.sessions.begin() as db:
            g1 = Group(name="Група Пайтон", telegram_id="-1001")
            g2 = Group(name="Група Дизайн", telegram_id="-1002")
            db.add_all([g1, g2])
            db.flush()
            self.group_ids = [g1.id, g2.id]

            am = AutoMessage(
                group_id=g1.id,
                message="Початковий текст розсилки",
                send_time="18:00",
                send_day="понеділок",
                repeat_count=3,
                is_active=1,
            )
            db.add(am)
            db.flush()
            self.auto_msg_id = am.id

        app = FastAPI()
        app.include_router(messages.router, prefix="/api")
        app.include_router(auto_messages.router, prefix="/api")

        def override_db():
            with self.sessions() as db:
                yield db

        app.dependency_overrides[get_db] = override_db
        self.client = TestClient(app)

    def tearDown(self):
        self.client.close()
        self.engine.dispose()

    def test_parse_schedule_date_validation(self):
        self.assertIsNone(messages._parse_schedule_date(None))
        self.assertIsNone(messages._parse_schedule_date("   "))

        past = (datetime.now() - timedelta(minutes=5)).isoformat(timespec="minutes")
        with self.assertRaises(HTTPException) as err_past:
            messages._parse_schedule_date(past)
        self.assertEqual(err_past.exception.status_code, 400)

        too_far = (datetime.now() + timedelta(days=400)).isoformat(timespec="minutes")
        with self.assertRaises(HTTPException) as err_far:
            messages._parse_schedule_date(too_far)
        self.assertEqual(err_far.exception.status_code, 400)

        with self.assertRaises(HTTPException) as err_bad:
            messages._parse_schedule_date("не-дата")
        self.assertEqual(err_bad.exception.status_code, 400)

        future = (datetime.now() + timedelta(hours=2)).replace(second=0, microsecond=0)
        parsed = messages._parse_schedule_date(future.isoformat(timespec="minutes"))
        self.assertEqual(parsed, future)

    def test_send_message_with_schedule_date_forwards_to_all_selected_groups(self):
        future = (datetime.now() + timedelta(hours=3)).replace(second=0, microsecond=0)
        send_mock = AsyncMock(return_value={"ok": True, "description": "OK", "message_ids": [101]})

        with patch.object(messages, "pyrogram_manager", SimpleNamespace(is_connected=True)), \
             patch.object(messages, "send_pyrogram_message", send_mock), \
             patch.object(messages, "log_event"):
            response = self.client.post(
                "/api/messages/send",
                data={
                    "group_ids": json.dumps(self.group_ids),
                    "message": "Тестове відкладене повідомлення",
                    "stored_files": "[]",
                    "stickers": "[]",
                    "schedule_date": future.isoformat(timespec="minutes"),
                },
            )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["scheduled_for"], future.isoformat(timespec="minutes"))
        self.assertEqual(len(body["results"]), 2)
        self.assertTrue(all(item["success"] for item in body["results"]))
        self.assertEqual(send_mock.await_count, 2)
        for call in send_mock.await_args_list:
            self.assertEqual(call.kwargs["schedule_date"], future)
            self.assertIn("Відкладена відправка", call.kwargs["queue_label"])

    def test_send_message_rejects_past_schedule_date_before_sending(self):
        past = (datetime.now() - timedelta(minutes=10)).isoformat(timespec="minutes")
        send_mock = AsyncMock()
        with patch.object(messages, "pyrogram_manager", SimpleNamespace(is_connected=True)), \
             patch.object(messages, "send_pyrogram_message", send_mock):
            response = self.client.post(
                "/api/messages/send",
                data={
                    "group_ids": json.dumps(self.group_ids),
                    "message": "Застарілий час",
                    "schedule_date": past,
                },
            )
        self.assertEqual(response.status_code, 400)
        send_mock.assert_not_awaited()

    def test_get_single_auto_message_and_send_now(self):
        # Перевіряємо отримання деталей розсилки
        detail_res = self.client.get(f"/api/auto-messages/{self.auto_msg_id}")
        self.assertEqual(detail_res.status_code, 200)
        data = detail_res.json()
        self.assertEqual(data["id"], self.auto_msg_id)
        self.assertEqual(data["message"], "Початковий текст розсилки")
        self.assertEqual(data["group"]["name"], "Група Пайтон")

        missing_res = self.client.get("/api/auto-messages/999999")
        self.assertEqual(missing_res.status_code, 404)

        # Коли Telegram не підключений — повертаємо 400
        with patch.object(auto_messages, "pyrogram_manager", SimpleNamespace(is_connected=False)):
            offline_res = self.client.post(f"/api/auto-messages/{self.auto_msg_id}/send-now")
        self.assertEqual(offline_res.status_code, 400)

        # Коли Telegram підключений — відправляємо миттєво без schedule_date
        send_mock = AsyncMock(return_value={"ok": True, "description": "OK", "message_ids": [55]})
        with patch.object(auto_messages, "pyrogram_manager", SimpleNamespace(is_connected=True)), \
             patch.object(auto_messages, "send_pyrogram_message", send_mock), \
             patch.object(auto_messages, "log_event"):
            now_res = self.client.post(f"/api/auto-messages/{self.auto_msg_id}/send-now")
        self.assertEqual(now_res.status_code, 200)
        self.assertTrue(now_res.json()["ok"])
        send_mock.assert_awaited_once()
        self.assertNotIn("schedule_date", send_mock.await_args.kwargs)


if __name__ == "__main__":
    unittest.main()
