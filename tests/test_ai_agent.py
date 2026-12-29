import asyncio
import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
BACKEND_DIR = os.path.join(ROOT_DIR, "backend")
for p in (ROOT_DIR, BACKEND_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

from database import Base  # noqa: E402
import models  # noqa: E402
import task_models  # noqa: E402
from models import (  # noqa: E402
    AiAgentChat,
    AiAgentPendingAction,
    Group,
    ParentReportLesson,
    ParentReportSettings,
    Template,
)
from task_models import PlannerItem  # noqa: E402
from routers import ai_agent as agent_router  # noqa: E402
from services import ai_agent as agent_service  # noqa: E402


class AiAgentTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
        Base.metadata.create_all(bind=self.engine)
        self.Session = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        self.db = self.Session()

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    def _seed_api_key(self, key="test-gemini-key", model="gemini-2.5-flash"):
        settings = ParentReportSettings(
            google_ai_api_key=key,
            google_ai_model=model,
        )
        self.db.add(settings)
        self.db.commit()
        return settings

    def test_status_and_model_switch(self):
        """Без ключа статус configured=False; з ключем можна перемикати модель і вона зберігається."""
        s0 = agent_router.get_agent_status(db=self.db)
        self.assertFalse(s0["configured"])

        self._seed_api_key()
        s1 = agent_router.get_agent_status(db=self.db)
        self.assertTrue(s1["configured"])
        self.assertEqual(s1["model"], "gemini-2.5-flash")

        upd = agent_router.update_agent_model(
            agent_router.UpdateAgentModelRequest(model="gemini-2.5-pro"),
            db=self.db,
        )
        self.assertTrue(upd["ok"])
        s2 = agent_router.get_agent_status(db=self.db)
        self.assertEqual(s2["model"], "gemini-2.5-pro")

    def test_multi_turn_tool_calling_creates_task_and_makeup_immediately(self):
        """Агент сам викликає create_task і set_extra_makeup_students без підтвердження та зберігає діалог."""
        self._seed_api_key()
        group = Group(name="Пайтон старт", telegram_id="-100111222333")
        self.db.add(group)
        self.db.flush()
        lesson = ParentReportLesson(
            group_name="Пайтон старт",
            telegram_group_id=group.id,
            day="Пн",
            start_time="18:00",
            course="Python Start",
            lesson_code="М2У5",
            duration_minutes=90,
        )
        self.db.add(lesson)
        self.db.commit()
        self.db.refresh(lesson)

        created = agent_router.create_agent_chat(db=self.db)
        chat_id = created["chat"]["id"]

        # 1-ша відповідь Gemini: 2 виклики інструментів
        resp1 = httpx.Response(200, json={
            "candidates": [{
                "content": {
                    "role": "model",
                    "parts": [
                        {
                            "functionCall": {
                                "name": "create_task",
                                "args": {
                                    "title": "Перевірити ДЗ у Python Start",
                                    "kind": "task",
                                    "date": "2026-12-30",
                                    "time": "16:00",
                                    "category": "preparation",
                                },
                            }
                        },
                        {
                            "functionCall": {
                                "name": "set_extra_makeup_students",
                                "args": {
                                    "lesson_id": lesson.id,
                                    "students": "Войтенко Роман, Ярина Артем",
                                },
                            }
                        },
                    ],
                }
            }]
        })
        # 2-га відповідь Gemini: фінальний текст
        resp2 = httpx.Response(200, json={
            "candidates": [{
                "content": {
                    "role": "model",
                    "parts": [{"text": "Готово! Задачу додано на завтра о 16:00, а учнів внесено на відпрацювання."}],
                }
            }]
        })

        with patch.object(agent_service, "_call_gemini", new=AsyncMock(side_effect=[resp1, resp2])):
            res = asyncio.run(agent_router.send_agent_message(
                chat_id,
                agent_router.SendAgentMessageRequest(message="Постав задачу перевірити ДЗ завтра о 16:00 і додай Романа на відпрацювання"),
                db=self.db,
            ))

        self.assertTrue(res["mutated"])
        self.assertEqual(len(res["assistant_message"]["tool_calls"]), 2)
        self.assertTrue(all(step["ok"] for step in res["assistant_message"]["tool_calls"]))
        self.assertIn("Готово!", res["assistant_message"]["content"])

        # Перевіряємо реальні зміни в БД
        tasks = self.db.query(PlannerItem).all()
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0].title, "Перевірити ДЗ у Python Start")
        self.db.refresh(lesson)
        self.assertEqual(lesson.extra_makeup_students, "Войтенко Роман, Ярина Артем")

        # Перевіряємо, що історія збереглася
        details = agent_router.get_agent_chat(chat_id, db=self.db)
        self.assertEqual(len(details["messages"]), 2)
        self.assertNotEqual(details["chat"]["title"], "Новий чат")

    def test_send_telegram_requires_confirmation_and_supports_text_edit(self):
        """Відправка в Telegram ніколи не виконується сама — тільки через картку підтвердження."""
        self._seed_api_key()
        group = Group(name="Граф.Дизайн", telegram_id="-100444555666")
        self.db.add(group)
        self.db.commit()
        self.db.refresh(group)

        chat_id = agent_router.create_agent_chat(db=self.db)["chat"]["id"]

        resp1 = httpx.Response(200, json={
            "candidates": [{
                "content": {
                    "role": "model",
                    "parts": [{
                        "functionCall": {
                            "name": "propose_send_telegram_message",
                            "args": {
                                "group_ids": [group.id],
                                "message": "Привіт! Нагадую про завтрашній урок о 18:00.",
                            },
                        }
                    }],
                }
            }]
        })
        resp2 = httpx.Response(200, json={
            "candidates": [{
                "content": {
                    "role": "model",
                    "parts": [{"text": "Підготував повідомлення для Граф.Дизайн. Натисніть «Підтвердити»."}],
                }
            }]
        })

        send_mock = AsyncMock(return_value={"success": True})
        fake_manager = SimpleNamespace(is_connected=True, client=MagicMock())

        with patch.object(agent_service, "_call_gemini", new=AsyncMock(side_effect=[resp1, resp2])), \
                patch("routers.messages._send_to_one_group", new=send_mock), \
                patch("pyrogram_client.pyrogram_manager", fake_manager):
            res = asyncio.run(agent_router.send_agent_message(
                chat_id,
                agent_router.SendAgentMessageRequest(message="Напиши Граф.Дизайн нагадування про урок"),
                db=self.db,
            ))
            # Поки користувач не натиснув «Підтвердити», відправка НЕ викликалася!
            send_mock.assert_not_awaited()
            self.assertEqual(len(res["pending_actions"]), 1)
            action_id = res["pending_actions"][0]["id"]
            self.assertEqual(res["pending_actions"][0]["status"], "pending")

            # Підтверджуємо з підредагованим текстом
            confirmed = asyncio.run(agent_router.confirm_agent_action(
                action_id,
                agent_router.ConfirmActionRequest(message="Привіт! Урок завтра о 18:30!"),
                db=self.db,
            ))
            self.assertTrue(confirmed["ok"])
            self.assertEqual(confirmed["action"]["status"], "confirmed")
            send_mock.assert_awaited_once()
            self.assertEqual(send_mock.await_args.args[1], "Привіт! Урок завтра о 18:30!")

            # Повторне підтвердження тієї ж дії заблоковане (409)
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(agent_router.confirm_agent_action(action_id, db=self.db))
            self.assertEqual(ctx.exception.status_code, 409)

    def test_cancel_pending_action_and_template_crud_tools(self):
        """Скасування картки видалення шаблону залишає шаблон цілим; save_template працює напряму."""
        chat_id = agent_router.create_agent_chat(db=self.db)["chat"]["id"]
        created_actions = []

        saved = asyncio.run(agent_service.execute_tool(
            "save_template",
            {"name": "Нагадування", "text": "Скоро урок!"},
            self.db,
            chat_id,
            created_actions,
        ))
        self.assertTrue(saved["ok"])
        tmpl_id = saved["id"]

        prop = asyncio.run(agent_service.execute_tool(
            "propose_delete_template",
            {"template_id": tmpl_id},
            self.db,
            chat_id,
            created_actions,
        ))
        self.assertTrue(prop["requires_confirmation"])
        action_id = prop["action_id"]

        cancelled = agent_router.cancel_agent_action(action_id, db=self.db)
        self.assertEqual(cancelled["action"]["status"], "cancelled")
        # Шаблон залишився у БД
        self.assertIsNotNone(self.db.get(Template, tmpl_id))

        # Видалення чату каскадно чистить історію і картки
        agent_router.delete_agent_chat(chat_id, db=self.db)
        self.assertIsNone(self.db.get(AiAgentChat, chat_id))
        self.assertIsNone(self.db.get(AiAgentPendingAction, action_id))

    def test_all_read_write_and_confirm_tools_execute_cleanly(self):
        """Наскрізна перевірка інструментів читання, оновлення, перенесення, паузи та створення автоповідомлень."""
        group = Group(name="Фронтенд", telegram_id="-100777888999")
        self.db.add(group)
        self.db.flush()
        lesson = ParentReportLesson(
            group_name="Фронтенд",
            telegram_group_id=group.id,
            day="Сб",
            start_time="14:00",
            course="Frontend",
            lesson_code="М1У3",
            duration_minutes=90,
        )
        self.db.add(lesson)
        self.db.commit()
        self.db.refresh(lesson)

        chat_id = agent_router.create_agent_chat(db=self.db)["chat"]["id"]
        created_actions = []

        # Читання основних розділів
        overview = asyncio.run(agent_service.execute_tool("get_app_overview", {}, self.db, chat_id, created_actions))
        self.assertEqual(overview["total_groups"], 1)

        groups_res = asyncio.run(agent_service.execute_tool("list_groups", {"query": "Фронтенд"}, self.db, chat_id, created_actions))
        self.assertEqual(groups_res["count"], 1)

        asyncio.run(agent_service.execute_tool("list_categories", {}, self.db, chat_id, created_actions))
        asyncio.run(agent_service.execute_tool("get_today_lessons", {}, self.db, chat_id, created_actions))
        sched = asyncio.run(agent_service.execute_tool("get_lessons_schedule", {"query": "Фронтенд"}, self.db, chat_id, created_actions))
        self.assertEqual(sched["count"], 1)
        asyncio.run(agent_service.execute_tool("get_pending_reports", {}, self.db, chat_id, created_actions))
        asyncio.run(agent_service.execute_tool("get_report_history", {"limit": 5}, self.db, chat_id, created_actions))
        asyncio.run(agent_service.execute_tool("get_recent_logs", {"limit": 5}, self.db, chat_id, created_actions))

        # Перенесення і пауза уроку
        postponed = asyncio.run(agent_service.execute_tool(
            "postpone_lesson",
            {"lesson_id": lesson.id, "date": "2027-01-05", "time": "17:00"},
            self.db,
            chat_id,
            created_actions,
        ))
        self.assertTrue(postponed["ok"])
        paused = asyncio.run(agent_service.execute_tool(
            "toggle_lesson_pause",
            {"lesson_id": lesson.id, "paused": True},
            self.db,
            chat_id,
            created_actions,
        ))
        self.assertTrue(paused["is_paused"])

        # Створення, оновлення і видалення задачі з підтвердженням
        task_res = asyncio.run(agent_service.execute_tool(
            "create_task",
            {"title": "Підготувати слайди", "kind": "task", "date": "2026-12-31"},
            self.db,
            chat_id,
            created_actions,
        ))
        upd_task = asyncio.run(agent_service.execute_tool(
            "update_task",
            {"task_id": task_res["id"], "status": "done"},
            self.db,
            chat_id,
            created_actions,
        ))
        self.assertEqual(upd_task["status"], "done")
        listed_tasks = asyncio.run(agent_service.execute_tool(
            "list_tasks",
            {"bucket": "all", "include_completed": True},
            self.db,
            chat_id,
            created_actions,
        ))
        self.assertGreaterEqual(listed_tasks["count"], 1)

        del_prop = asyncio.run(agent_service.execute_tool(
            "propose_delete_task",
            {"task_id": task_res["id"]},
            self.db,
            chat_id,
            created_actions,
        ))
        del_confirmed = asyncio.run(agent_router.confirm_agent_action(del_prop["action_id"], db=self.db))
        self.assertEqual(del_confirmed["action"]["status"], "confirmed")

        # Автоповідомлення: пропозиція -> підтвердження -> список
        auto_prop = asyncio.run(agent_service.execute_tool(
            "propose_create_auto_message",
            {
                "group_ids": [group.id],
                "message": "Нагадування про урок!",
                "send_day": "sat",
                "send_time": "12:00",
                "repeat_count": 2,
            },
            self.db,
            chat_id,
            created_actions,
        ))
        with patch("routers.auto_messages.schedule_auto_message"), \
                patch("routers.auto_messages.schedule_created_auto_message_in_telegram", new=AsyncMock()):
            auto_conf = asyncio.run(agent_router.confirm_agent_action(auto_prop["action_id"], db=self.db))
        self.assertEqual(auto_conf["action"]["status"], "confirmed")
        auto_list = asyncio.run(agent_service.execute_tool("list_auto_messages", {}, self.db, chat_id, created_actions))
        self.assertEqual(auto_list["count"], 1)


if __name__ == "__main__":
    unittest.main()
