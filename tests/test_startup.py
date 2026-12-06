import asyncio
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import httpx
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
import main
from logika_client import LogikaClient
from models import Base, LogikaSettings, ParentReportLesson
from services.logika_session import BACKGROUND_LOGIN_COOLDOWN_SECONDS
from startup_state import startup_state


class StartupTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.engine = create_engine(f"sqlite:///{self.tmp.name}/test.db")
        Base.metadata.create_all(self.engine)
        self.sessions = sessionmaker(bind=self.engine)
        self.stack = ExitStack()
        self.stack.enter_context(patch.object(main.logika, "SessionLocal", self.sessions))
        self.stack.enter_context(patch.object(main.logika, "credential_lock", asyncio.Lock()))
        for target, value in [
            ("engine", self.engine), ("SessionLocal", self.sessions),
            ("ensure_schema_migrations", Mock()),
            ("pyrogram_manager", SimpleNamespace(is_connected=False, disconnect=AsyncMock())),
        ]:
            self.stack.enter_context(patch.object(main, target, value))
        for target in ["services.planner.schema.ensure_planner_migrations",
                       "services.planner.reminders.init_scheduler",
                       "main.parents_report.init_scheduler", "main.auto_messages.init_scheduler",
                       "main.auto_messages.scheduler.start", "main.auto_messages.scheduler.shutdown",
                       "main.stickers.cancel_sticker_cache_warmup", "main.logika.log_event", "logger.log_event"]:
            self.stack.enter_context(patch(target))
        self.stack.enter_context(patch.object(main.planner_google.oauth, "stop", AsyncMock()))
        startup_state.reset()

    def tearDown(self):
        self.stack.close()
        self.engine.dispose()
        self.tmp.cleanup()
        startup_state.reset()

    async def test_http_and_settings_respond_while_both_services_are_waiting(self):
        entered = {name: asyncio.Event() for name in ("telegram", "logika")}
        release = asyncio.Event()
        async def slow(name):
            startup_state.set(name, "running", f"Connecting {name}")
            entered[name].set()
            await release.wait()
            startup_state.set(name, "done", f"Connected {name}")
        with patch.object(main, "_startup_telegram", lambda: slow("telegram")), \
             patch.object(main, "_startup_logika", lambda: slow("logika")):
            async with main.lifespan(main.app):
                await asyncio.wait_for(asyncio.gather(*(e.wait() for e in entered.values())), 1)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test") as client:
                    for path in ("/health", "/api/startup", "/"):
                        response = await asyncio.wait_for(client.get(path), 0.5)
                        self.assertEqual(response.status_code, 200)
                    status = (await client.get("/api/startup")).json()
                    self.assertTrue(status["ready"])
                    self.assertFalse(status["finished"])
                db = self.sessions()
                try:
                    with patch.object(main.settings, "pyrogram_manager", SimpleNamespace(is_connected=False)), \
                         patch.object(main.settings, "_safe_settings_response", return_value={"has_session": True}):
                        result = await asyncio.wait_for(main.settings.get_bot_settings(db), 0.5)
                        self.assertTrue(result["has_session"])
                finally:
                    db.close()
                release.set()
                await asyncio.gather(*main.app.state.startup_tasks)
                self.assertTrue(startup_state.snapshot()["finished"])

    async def test_shutdown_cancels_services_before_disconnecting_and_closing_database(self):
        cancelled = []
        async def pending(name):
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.append(name)
        async def disconnect():
            self.assertEqual(set(cancelled), {"telegram", "logika", "logika_maintenance"})
        main.pyrogram_manager.disconnect.side_effect = disconnect
        with patch.object(main, "_startup_telegram", lambda: pending("telegram")), \
             patch.object(main, "_startup_logika", lambda: pending("logika")), \
             patch.object(main.logika, "maintain_session_periodically", lambda: pending("logika_maintenance")):
            async with main.lifespan(main.app):
                await asyncio.sleep(0.01)
            self.assertTrue(all(task.done() for task in main.app.state.startup_tasks))
            main.pyrogram_manager.disconnect.assert_awaited_once()

    async def test_close_to_tray_keeps_logika_maintenance_running(self):
        with patch.object(sys, "path", [str(Path(__file__).resolve().parents[1]), *sys.path]):
            import desktop_app

        loop = asyncio.get_running_loop()
        started, hidden, checked_while_hidden = (asyncio.Event() for _ in range(3))
        window = Mock()
        window.hide.side_effect = lambda: loop.call_soon_threadsafe(hidden.set)
        server = SimpleNamespace(should_exit=False)

        async def check_session():
            if hidden.is_set():
                checked_while_hidden.set()
                return 30
            started.set()
            await hidden.wait()
            return 0

        with ExitStack() as stack:
            for target, value in (
                ("_window", window), ("_allow_window_close", False),
                ("_tray_ready", Mock(is_set=Mock(return_value=True))), ("_tray", None),
                ("_shutdown_requested", desktop_app.threading.Event()), ("_backend_server", server),
                ("_backend_loop", loop), ("_widget_manager", None), ("_window_size_store", Mock()),
                ("_on_main_window_resized", Mock()), ("_start_exit_worker", Mock()),
                ("_destroy_window_safely", Mock()), ("log_launcher", Mock()),
            ):
                stack.enter_context(patch.object(desktop_app, target, value))
            stack.enter_context(patch.object(main, "_startup_telegram", AsyncMock()))
            stack.enter_context(patch.object(main, "_startup_logika", AsyncMock()))
            stack.enter_context(patch.object(main.logika, "maintain_session", check_session))
            async with main.lifespan(main.app):
                await asyncio.wait_for(started.wait(), 2)
                self.assertFalse(desktop_app.on_closing())
                await asyncio.wait_for(checked_while_hidden.wait(), 2)
                window.hide.assert_called_once()
                self.assertFalse(desktop_app._shutdown_requested.is_set())
                self.assertFalse(server.should_exit)

                desktop_app._on_quit(None, None)
                self.assertTrue(desktop_app._shutdown_requested.is_set())
                self.assertTrue(server.should_exit)

    async def test_offline_and_timeout_finish_with_visible_error(self):
        for timeout, error in [(1, OSError("network offline")), (0.01, None)]:
            async def fail():
                if error:
                    raise error
                await asyncio.Event().wait()
            await main._run_startup_service("logika", fail, timeout)
            step = startup_state.snapshot()["steps"]["logika"]
            self.assertEqual(step["state"], "error")
            self.assertIn("Збережені дані", step["message"])

    async def test_late_startup_failure_does_not_replace_newer_success(self):
        entered, release = asyncio.Event(), asyncio.Event()

        async def delayed_failure():
            startup_state.set('logika', 'running', 'Спроба оновлення')
            entered.set()
            await release.wait()
            raise OSError('Previous request failed')

        work = asyncio.create_task(main._run_startup_service('logika', delayed_failure, 1))
        await entered.wait()
        startup_state.set('logika', 'done', 'Дані оновлено звичайною синхронізацією')
        release.set()
        await work
        self.assertEqual(startup_state.snapshot()['steps']['logika'], {
            'state': 'done', 'message': 'Дані оновлено звичайною синхронізацією',
        })

    async def test_logika_not_configured_or_disabled_does_not_connect(self):
        with patch.object(main.logika, "sync_schedule", AsyncMock()) as sync:
            await main._startup_logika()
            db = self.sessions()
            db.add(LogikaSettings(login="fake", password="fake", auto_sync_enabled=0))
            db.commit()
            db.close()
            await main._startup_logika()
            sync.assert_not_awaited()
            self.assertEqual(startup_state.snapshot()["steps"]["logika"]["state"], "skipped")

    async def test_logika_startup_recovers_missing_session_outside_lesson_and_syncs(self):
        now_kyiv = datetime(2026, 12, 7, 9, 0, tzinfo=main.parents_report.KYIV_TZ)  # Понеділок 09:00
        with self.sessions() as db:
            db.add(LogikaSettings(login="fake", password="fake", auto_sync_enabled=1))
            # Урок лише у вівторок о 18:00 — зараз уроку немає.
            db.add(ParentReportLesson(group_name="Група Вт", day="ВТ", start_time="18:00", duration_minutes=90))
            db.commit()

        def fake_auth(client):
            client.access_token = "fresh-access"
            client.refresh_token = "fresh-refresh"
            client.xsrf_token = "fresh-xsrf"
            client.token_expires_at = (now_kyiv + timedelta(hours=1)).isoformat()

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return now_kyiv.astimezone(tz) if tz else now_kyiv.replace(tzinfo=None)

        with patch.object(main.parents_report, "datetime", Clock), \
             patch.object(LogikaClient, "authenticate", autospec=True, side_effect=fake_auth) as login, \
             patch.object(main.logika, "sync_schedule", AsyncMock(return_value={"updated": 2, "added": 1})) as sync:
            await main._startup_logika()

        login.assert_called_once()
        sync.assert_awaited_once()
        step = startup_state.snapshot()["steps"]["logika"]
        self.assertEqual(step["state"], "done")
        with self.sessions() as db:
            saved = db.query(LogikaSettings).one()
            self.assertEqual((saved.access_token, saved.refresh_token), ("fresh-access", "fresh-refresh"))
            self.assertIsNotNone(saved.last_background_login_at)

    async def test_logika_startup_recovers_revoked_session_outside_lesson_and_syncs(self):
        now_kyiv = datetime(2026, 12, 7, 9, 0, tzinfo=main.parents_report.KYIV_TZ)
        with self.sessions() as db:
            db.add(LogikaSettings(login="fake", password="fake", access_token="stale",
                                  refresh_token="stale-r", auto_sync_enabled=1))
            db.commit()

        calls = 0

        async def sync_side_effect(db):
            nonlocal calls
            calls += 1
            if calls == 1:
                # Імітуємо, що під час першої спроби сервер відхилив стару сесію.
                cfg = db.query(LogikaSettings).one()
                cfg.access_token = cfg.refresh_token = cfg.xsrf_token = None
                db.commit()
                raise main.HTTPException(status_code=401, detail="revoked")
            return {"updated": 3, "added": 0}

        def fake_auth(client):
            client.access_token = "recovered-access"
            client.refresh_token = "recovered-refresh"

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return now_kyiv.astimezone(tz) if tz else now_kyiv.replace(tzinfo=None)

        with patch.object(main.parents_report, "datetime", Clock), \
             patch.object(LogikaClient, "authenticate", autospec=True, side_effect=fake_auth) as login, \
             patch.object(main.logika, "sync_schedule", AsyncMock(side_effect=sync_side_effect)) as sync:
            await main._startup_logika()

        login.assert_called_once()
        self.assertEqual(sync.await_count, 2)
        self.assertEqual(startup_state.snapshot()["steps"]["logika"]["state"], "done")

    async def test_logika_startup_skips_recovery_during_active_or_imminent_lesson(self):
        # Понеділок: урок о 18:00–19:30; перевіряємо о 17:50 (за 10 хв до уроку) і о 18:30 (посеред уроку).
        with self.sessions() as db:
            db.add(LogikaSettings(login="fake", password="fake", auto_sync_enabled=1))
            db.add(ParentReportLesson(group_name="Група Пн", day="ПН", start_time="18:00", duration_minutes=90))
            db.commit()

        for hour, minute in ((17, 50), (18, 30)):
            with self.subTest(time=f"{hour}:{minute:02d}"):
                now_kyiv = datetime(2026, 12, 7, hour, minute, tzinfo=main.parents_report.KYIV_TZ)

                class Clock(datetime):
                    @classmethod
                    def now(cls, tz=None):
                        return now_kyiv.astimezone(tz) if tz else now_kyiv.replace(tzinfo=None)

                with patch.object(main.parents_report, "datetime", Clock), \
                     patch.object(LogikaClient, "authenticate") as login, \
                     patch.object(main.logika, "sync_schedule", AsyncMock()) as sync:
                    await main._startup_logika()

                login.assert_not_called()
                sync.assert_not_awaited()
                step = startup_state.snapshot()["steps"]["logika"]
                self.assertEqual(step["state"], "skipped")
                self.assertIn("триває урок", step["message"])

    async def test_logika_startup_respects_cooldown_across_rapid_restarts(self):
        now_ts = 1_700_000_000
        with self.sessions() as db:
            db.add(LogikaSettings(
                login="fake",
                password="fake",
                auto_sync_enabled=1,
                last_background_login_at=now_ts - (BACKGROUND_LOGIN_COOLDOWN_SECONDS - 60),
            ))
            db.commit()

        with patch("services.logika_session.time", return_value=now_ts), \
             patch.object(LogikaClient, "authenticate") as login, \
             patch.object(main.logika, "sync_schedule", AsyncMock()) as sync:
            await main._startup_logika()

        login.assert_not_called()
        sync.assert_not_awaited()
        self.assertEqual(startup_state.snapshot()["steps"]["logika"]["state"], "skipped")

    async def test_logika_maintenance_first_checks_without_an_initial_sleep(self):
        with patch.object(main.logika, "maintain_session", AsyncMock(return_value=17)) as check, \
             patch.object(main.logika.asyncio, "sleep", AsyncMock(side_effect=asyncio.CancelledError)) as sleep:
            with self.assertRaises(asyncio.CancelledError):
                await main.logika.maintain_session_periodically()
        check.assert_awaited_once()
        sleep.assert_awaited_once_with(17)

    async def test_logika_session_renews_for_a_week_while_no_reports_are_due(self):
        now = datetime(2026, 12, 1, 10, tzinfo=timezone.utc)
        refresh_number = 0
        last_refresh = now

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return now.astimezone(tz) if tz else now.replace(tzinfo=None)

        def respond(request):
            nonlocal refresh_number, last_refresh
            if request.url.path == '/csrf-token':
                return httpx.Response(200, json={'token': 'csrf'})
            self.assertEqual(request.url.path, '/auth/refresh_token')
            self.assertEqual(json.loads(request.content)['refreshToken'], 'opaque-refresh')
            self.assertEqual(request.headers['Authorization'], f'Bearer access-{refresh_number}')
            self.assertGreaterEqual(now - last_refresh, timedelta(hours=1))
            if now - last_refresh > timedelta(days=1):
                return httpx.Response(401, json={'messageCode': 'invalid_refresh_token'})
            refresh_number += 1
            last_refresh = now
            return httpx.Response(200, json={'isActive': True, 'accessToken': f'access-{refresh_number}',
                  'refreshToken': 'opaque-refresh', 'expirationDate': (now + timedelta(hours=1)).isoformat()})

        with self.sessions.begin() as db:
            db.add(LogikaSettings(login='example', password='example', access_token='access-0',
                refresh_token='opaque-refresh', xsrf_token='csrf', token_expires_at=(now + timedelta(hours=1)).isoformat(),
                auto_sync_enabled=0))
        http_client = httpx.Client
        transport = httpx.MockTransport(respond)
        report_lock = asyncio.Lock()
        with patch.object(main.logika, '_sync_lock', report_lock), \
             patch.object(main.logika, 'datetime', Clock), \
             patch('logika_client.httpx.Client', side_effect=lambda **kwargs: http_client(transport=transport, **kwargs)), \
             patch.object(LogikaClient, 'authenticate', side_effect=AssertionError('Password login')) as login:
            await main.logika.maintain_session()
            self.assertEqual(refresh_number, 0)
            for hour in range(168):
                now += timedelta(minutes=55)
                self.assertEqual(await main.logika.maintain_session(), 30)
                self.assertEqual(refresh_number, hour)
                now += timedelta(minutes=4, seconds=55)
                self.assertEqual(await main.logika.maintain_session(), 5)
                now += timedelta(seconds=5)
                async with report_lock:
                    await asyncio.wait_for(main.logika.maintain_session(), 1)
                self.assertEqual(refresh_number, hour + 1)
            login.assert_not_called()
        with self.sessions() as db:
            settings = db.query(LogikaSettings).one()
            self.assertEqual(settings.refresh_token, 'opaque-refresh')
            self.assertEqual(settings.access_token, 'access-168')
            self.assertIsNone(settings.last_background_login_at)
            self.assertIsNone(settings.last_sync_at)

    async def test_logika_maintenance_preserves_session_until_explicit_rejection(self):
        with self.sessions.begin() as db:
            db.add(LogikaSettings(login='example', password='example', access_token='access', refresh_token='refresh',
                xsrf_token='csrf', token_expires_at='2020-01-01T00:00:00Z'))
        http_client = httpx.Client
        requests = []
        responses = [httpx.ConnectError('Offline'), httpx.Response(401),
                     httpx.Response(401, json={'messageCode': 'invalid_refresh_token'})]

        def respond(request):
            requests.append(request.url.path)
            result = responses.pop(0)
            if isinstance(result, Exception):
                raise result
            return result

        with patch('logika_client.httpx.Client', side_effect=lambda **kwargs: http_client(transport=httpx.MockTransport(respond), **kwargs)), \
             patch.object(LogikaClient, 'authenticate', side_effect=AssertionError('Password login')) as login:
            for _ in range(2):
                self.assertEqual(await main.logika.maintain_session(), 60)
                with self.sessions() as db:
                    self.assertEqual(db.query(LogikaSettings).one().refresh_token, 'refresh')
            await main.logika.maintain_session()
            await main.logika.maintain_session()
            login.assert_not_called()
        self.assertEqual(requests, ['/auth/refresh_token'] * 3)
        with self.sessions() as db:
            settings = db.query(LogikaSettings).one()
            self.assertIsNone(settings.refresh_token)
            self.assertIsNone(settings.last_background_login_at)

    async def test_telegram_restores_scheduling_before_optional_group_sync(self):
        client = SimpleNamespace(has_session=lambda: True, connect_with_session=AsyncMock(return_value=True))
        order = []
        async def scheduling():
            order.append("messages")
        async def groups(_db):
            order.append("groups")
            raise OSError("group list unavailable")
        with patch.object(main, "pyrogram_manager", client), \
             patch.object(main, "get_effective_credentials", return_value=SimpleNamespace(api_id=1, api_hash="test")), \
             patch.object(main.auto_messages, "schedule_telegram_messages", scheduling), \
             patch.object(main.groups, "sync_telegram_groups", groups), \
             patch.object(main.stickers, "schedule_sticker_cache_warmup"):
            await main._run_startup_service("telegram", main._startup_telegram, 1)
        self.assertEqual(order, ["messages", "groups"])
        self.assertEqual(startup_state.snapshot()["steps"]["telegram"]["state"], "error")


class LauncherProgressTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        import desktop_app
        cls.launcher = desktop_app

    def test_status_does_not_wait_for_unloaded_webview(self):
        window = Mock()
        window.events.loaded.is_set.return_value = False
        with patch.object(self.launcher, "_loading_target", return_value=window):
            self.assertFalse(self.launcher._set_loading_status("Перевіряємо базу…"))
        window.evaluate_js.assert_not_called()

    def test_splash_stays_until_http_interface_has_loaded(self):
        window, splash = Mock(), Mock()
        window.get_current_url.return_value = "about:blank"
        with patch.object(self.launcher, "_window", window), \
             patch.object(self.launcher, "_splash_window", splash), \
             patch.object(self.launcher, "_get_widget_manager") as widgets, \
             patch.object(self.launcher, "log_launcher"):
            self.launcher._on_interface_loaded()
            splash.destroy.assert_not_called()
            window.get_current_url.return_value = "http://127.0.0.1:8001/"
            self.launcher._on_interface_loaded()
            splash.destroy.assert_called_once()
            widgets.return_value.start.assert_called_once()


if __name__ == "__main__":
    unittest.main()
