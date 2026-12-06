import asyncio
from pathlib import Path
from datetime import datetime, timedelta, timezone
import json
import sys
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import UUID

import httpx
from fastapi import HTTPException
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from logika_client import (
    LOGIKA_RECONNECT_MESSAGE,
    LOGIKA_STANDBY_MESSAGE,
    LogikaAuthError,
    LogikaClient,
    LogikaSessionExpired,
)
from models import LogikaSettings
from services.logika_session import BACKGROUND_LOGIN_COOLDOWN_SECONDS, LogikaSession
from startup_state import startup_state


class ExplicitLogikaLoginTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from routers import logika

        self.logika = logika
        engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        self.addCleanup(engine.dispose)
        LogikaSettings.__table__.create(engine)
        self.sessions = sessionmaker(bind=engine)
        self.enterContext(patch.object(logika, "_sync_lock", asyncio.Lock()))
        self.enterContext(patch.object(logika, "credential_lock", asyncio.Lock()))
        self.enterContext(patch.object(logika, "log_event"))
        startup_state.reset()
        self.addCleanup(startup_state.reset)

    async def test_revoked_same_account_can_explicitly_relogin_and_keeps_teacher_profile(self):
        with self.sessions.begin() as db:
            db.add(LogikaSettings(login="saved", password="saved-test-password", teacher_name="Teacher",
                                  teacher_id=22, last_sync_count=8, last_error=LOGIKA_RECONNECT_MESSAGE))

        def authenticate(client):
            client.access_token, client.refresh_token, client.xsrf_token = "re-access", "re-refresh", "re-xsrf"

        with self.sessions() as db, \
             patch.object(LogikaClient, "authenticate", autospec=True, side_effect=authenticate) as login, \
             patch.object(LogikaClient, "get_schedule", return_value=[]):
            result = await self.logika.login_logika(self.logika.LoginRequest(login=" SAVED ", password="typed"), db)
            settings = db.query(LogikaSettings).one()
            self.assertEqual((settings.access_token, settings.refresh_token, settings.xsrf_token),
                             ("re-access", "re-refresh", "re-xsrf"))
            self.assertEqual((settings.teacher_name, settings.teacher_id), ("Teacher", 22))
            self.assertIsNone(settings.last_error)
        self.assertTrue(result["success"])
        self.assertEqual(startup_state.snapshot()["steps"]["logika"]["state"], "done")
        login.assert_called_once()

    async def test_reconnect_restores_saved_account_without_retyping_password(self):
        with self.sessions() as db:
            with self.assertRaises(HTTPException) as not_configured:
                await self.logika.reconnect_logika(db)
        self.assertEqual(not_configured.exception.status_code, 400)

        with self.sessions.begin() as db:
            settings = db.query(LogikaSettings).one()
            settings.login = "saved"
            settings.password = "saved-secret"
            settings.teacher_name = "Teacher"
            settings.teacher_id = 22
            settings.last_error = LOGIKA_RECONNECT_MESSAGE

        def authenticate(client):
            self.assertEqual((client.login_user, client.password), ("saved", "saved-secret"))
            client.access_token, client.refresh_token, client.xsrf_token = "rec-access", "rec-refresh", "rec-xsrf"

        with self.sessions() as db, \
             patch.object(LogikaClient, "authenticate", autospec=True, side_effect=authenticate) as login, \
             patch.object(LogikaClient, "get_schedule", return_value=[]):
            first = await self.logika.reconnect_logika(db)
            second = await self.logika.reconnect_logika(db)
            settings = db.query(LogikaSettings).one()
            self.assertEqual((settings.access_token, settings.refresh_token), ("rec-access", "rec-refresh"))
            self.assertIsNone(settings.last_error)
        self.assertTrue(first["success"] and second["success"])
        login.assert_called_once()

    async def test_already_connected_account_is_not_signed_in_twice(self):
        with self.sessions.begin() as db:
            db.add(LogikaSettings(login="saved", password="test-password", access_token="existing"))
        with self.sessions() as db, patch.object(LogikaClient, "authenticate") as login:
            result = await self.logika.login_logika(self.logika.LoginRequest(login="saved", password="test-password"), db)
        self.assertTrue(result["success"])
        login.assert_not_called()

    async def test_cancelled_explicit_login_still_finishes_under_both_locks(self):
        entered, release = threading.Event(), threading.Event()
        def authenticate(client):
            self.assertEqual(client.login_user, "independent")
            entered.set()
            self.assertTrue(release.wait(2))
            client.access_token, client.refresh_token, client.xsrf_token = "new-access", "new-refresh", "new-xsrf"

        async def start():
            with self.sessions() as db:
                await self.logika.login_logika(self.logika.LoginRequest(login="independent", password="typed"), db)

        with patch.object(LogikaClient, "authenticate", autospec=True, side_effect=authenticate), \
             patch.object(LogikaClient, "get_schedule", return_value=[{"teacher": {"key": 22}}]):
            work = asyncio.create_task(start())
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 2))
                work.cancel()
                await asyncio.sleep(0)
                self.assertTrue(self.logika._sync_lock.locked() and self.logika.credential_lock.locked())
            finally:
                release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await work
        with self.sessions() as db:
            settings = db.query(LogikaSettings).one()
            self.assertEqual((settings.login, settings.teacher_id, settings.refresh_token), ("independent", 22, "new-refresh"))
            self.assertIsNone(settings.last_error)


class LogikaSessionTests(unittest.TestCase):
    def setUp(self):
        self.requests = []
        self.responses = []
        self.new_expiry = (datetime.now(timezone.utc) + timedelta(hours=2)).replace(tzinfo=None).isoformat()
        transport = httpx.MockTransport(self.respond)
        http_client = httpx.Client
        client_patch = patch("logika_client.httpx.Client", side_effect=lambda **kwargs:
                             http_client(transport=transport, **kwargs))
        login_patch = patch.object(LogikaClient, "authenticate",
                                   side_effect=AssertionError("Unexpected password login"))
        self.addCleanup(client_patch.stop)
        self.addCleanup(login_patch.stop)
        client_patch.start()
        self.authenticate = login_patch.start()

    def tearDown(self):
        self.authenticate.assert_not_called()
        request_ids = [request.headers.get("Request-Id", "") for request in self.requests]
        for request_id in request_ids:
            self.assertEqual(UUID(request_id).version, 4)
        self.assertEqual(len(request_ids), len(set(request_ids)))

    def respond(self, request):
        self.requests.append(request)
        self.assertTrue(self.responses, f"Unexpected request: {request.method} {request.url.path}")
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response() if callable(response) else response

    @staticmethod
    def saved_client(access_token="old-access", refresh_token="old-refresh", xsrf_token="example-xsrf",
                     token_expires_at=None):
        return LogikaClient(login="example", password="example", access_token=access_token,
                            refresh_token=refresh_token, xsrf_token=xsrf_token,
                            token_expires_at=token_expires_at)

    def refresh_payload(self, **changes):
        return {"accessToken": "new-access", "refreshToken": "new-refresh", "isActive": True,
                "expirationDate": self.new_expiry, **changes}

    def renewal_responses(self):
        return [httpx.Response(200, json=self.refresh_payload()),
                httpx.Response(200, json={"token": "new-xsrf"})]

    def calls(self):
        return [(r.method, r.url.path) for r in self.requests]

    def test_no_access_token_never_attempts_password_login_or_requests(self):
        self.assertTrue(issubclass(LogikaSessionExpired, LogikaAuthError))
        with self.assertRaises(LogikaSessionExpired):
            self.saved_client(access_token=None).get_group_schedule(77)
        self.assertEqual(self.requests, [])

    def test_working_access_token_does_not_need_refresh(self):
        self.responses = [httpx.Response(200, json={"content": [{"id": 101}], "last": True})]
        self.assertEqual(self.saved_client().get_group_schedule(77), [{"id": 101}])
        self.assertEqual(self.calls(), [("GET", "/schedule")])

    def test_rejected_access_without_refresh_token_requires_reconnect(self):
        self.responses = [httpx.Response(401)]
        with self.assertRaises(LogikaSessionExpired):
            self.saved_client(refresh_token=None).get_group_schedule(77)
        self.assertEqual(self.calls(), [("GET", "/schedule")])

    def test_rejected_refresh_requires_reconnect_without_password_login(self):
        for status in (400, 401, 403):
            with self.subTest(status=status):
                self.requests.clear()
                self.responses = [httpx.Response(401), httpx.Response(status, json={"messageCode": "invalid_refresh_token"})]
                with self.assertRaises(LogikaSessionExpired):
                    self.saved_client().get_group_schedule(77)
                self.assertEqual(self.calls(), [("GET", "/schedule"), ("POST", "/auth/refresh_token")])

    def test_malformed_refresh_response_does_not_discard_existing_session(self):
        for response in (httpx.Response(200, json={}), httpx.Response(200, json={"accessToken": ""}),
                         httpx.Response(200, json={"accessToken": 42}), httpx.Response(200, json=[]),
                         httpx.Response(200, json=self.refresh_payload(isActive="true")),
                         httpx.Response(200, json=self.refresh_payload(refreshToken="")),
                         httpx.Response(200, json={"accessToken": "new", "refreshToken": "new"}),
                         httpx.Response(200, text="<html>Upstream unavailable</html>")):
            with self.subTest(content_type=response.headers.get("content-type")):
                self.requests.clear()
                self.responses = [httpx.Response(401), response]
                client = self.saved_client()
                with self.assertRaisesRegex(RuntimeError, "некоректну відповідь"):
                    client.get_group_schedule(77)
                self.assertEqual((client.access_token, client.refresh_token), ("old-access", "old-refresh"))
                self.assertEqual(self.calls(), [("GET", "/schedule"), ("POST", "/auth/refresh_token")])

    def test_refresh_success_retries_same_read_with_new_access_token(self):
        self.responses = [httpx.Response(401), *self.renewal_responses(),
            httpx.Response(200, json={"content": [{"id": 101}], "last": True})]
        client = self.saved_client()
        self.assertEqual(client.get_group_schedule(77), [{"id": 101}])
        self.assertEqual(self.calls(), [("GET", "/schedule"), ("POST", "/auth/refresh_token"),
                                       ("GET", "/csrf-token"), ("GET", "/schedule")])
        initial, refresh, csrf, retried = self.requests
        self.assertEqual(json.loads(refresh.content), {"refreshToken": "old-refresh"})
        self.assertEqual(retried.url, initial.url)
        self.assertEqual(initial.headers["Authorization"], "Bearer old-access")
        self.assertNotIn("X-XSRF-TOKEN", initial.headers)
        self.assertEqual(refresh.headers["Authorization"], "Bearer old-access")
        self.assertEqual(refresh.headers["X-XSRF-TOKEN"], "example-xsrf")
        self.assertEqual(csrf.headers["Authorization"], "Bearer new-access")
        self.assertNotIn("X-XSRF-TOKEN", csrf.headers)
        self.assertEqual(retried.headers["Authorization"], "Bearer new-access")
        self.assertEqual((client.access_token, client.refresh_token), ("new-access", "new-refresh"))
        self.assertEqual((client.xsrf_token, client.token_expires_at), ("new-xsrf", self.new_expiry))

    def test_inactive_refresh_requires_reconnect_without_password_login(self):
        self.responses = [httpx.Response(401), httpx.Response(200, json=self.refresh_payload(isActive=False))]
        with self.assertRaises(LogikaSessionExpired):
            self.saved_client().get_group_schedule(77)
        self.assertEqual(self.calls(), [("GET", "/schedule"), ("POST", "/auth/refresh_token")])

    def test_rotated_credentials_survive_temporary_csrf_failure_and_resume_without_login(self):
        for failure in (httpx.ConnectError("temporary"), httpx.Response(503),
                        httpx.Response(401), httpx.Response(200, json={}), httpx.Response(200, text="temporary")):
            with self.subTest(failure=type(failure).__name__):
                self.requests.clear()
                self.responses = [httpx.Response(401), httpx.Response(200, json=self.refresh_payload()), failure]
                client = self.saved_client()
                with self.assertRaises(Exception) as error:
                    client.get_group_schedule(77)
                self.assertNotIsInstance(error.exception, (LogikaSessionExpired, AssertionError))
                self.assertEqual((client.access_token, client.refresh_token, client.token_expires_at),
                                 ("new-access", "new-refresh", self.new_expiry))
                self.assertIsNone(client.xsrf_token)
                self.responses = [httpx.Response(200, json={"token": "recovered-xsrf"}),
                    httpx.Response(200, json={"content": [{"id": 102}], "last": True})]
                self.assertEqual(client.get_group_schedule(77), [{"id": 102}])
                self.assertEqual(client.xsrf_token, "recovered-xsrf")
                self.assertEqual(self.calls(), [("GET", "/schedule"), ("POST", "/auth/refresh_token"),
                    ("GET", "/csrf-token"), ("GET", "/csrf-token"), ("GET", "/schedule")])

    def test_new_process_recovers_missing_csrf_before_read_without_password_login(self):
        self.responses = [httpx.Response(200, json={"token": "new-xsrf"}),
                          httpx.Response(200, json={"content": [{"id": 101}], "last": True})]
        client = self.saved_client(xsrf_token=None, token_expires_at=self.new_expiry)
        self.assertEqual(client.get_group_schedule(77), [{"id": 101}])
        self.assertEqual(self.calls(), [("GET", "/csrf-token"), ("GET", "/schedule")])

    def test_expired_access_is_renewed_before_read(self):
        expiry = (datetime.now(timezone.utc) - timedelta(seconds=10)).replace(tzinfo=None).isoformat()
        self.responses = [*self.renewal_responses(),
            httpx.Response(200, json={"content": [{"id": 101}], "last": True})]
        self.assertEqual(self.saved_client(token_expires_at=expiry).get_group_schedule(77), [{"id": 101}])
        self.assertEqual(self.calls(), [("POST", "/auth/refresh_token"),
                                       ("GET", "/csrf-token"), ("GET", "/schedule")])

    def test_unexpired_access_is_not_renewed_early(self):
        expiry = (datetime.now(timezone.utc) + timedelta(seconds=20)).isoformat()
        self.responses = [httpx.Response(200, json={"content": [{"id": 101}], "last": True})]
        self.assertEqual(self.saved_client(token_expires_at=expiry).get_group_schedule(77), [{"id": 101}])
        self.assertEqual(self.calls(), [("GET", "/schedule")])

    def test_unauthorized_retry_does_not_refresh_twice_or_log_in(self):
        self.responses = [httpx.Response(401), *self.renewal_responses(),
                          httpx.Response(401)]
        client = self.saved_client()
        with self.assertRaises(httpx.HTTPStatusError):
            client.get_group_schedule(77)
        self.assertEqual(self.calls(), [("GET", "/schedule"), ("POST", "/auth/refresh_token"),
                                       ("GET", "/csrf-token"), ("GET", "/schedule")])
        self.assertEqual((client.access_token, client.refresh_token), ("new-access", "new-refresh"))

    def test_cancellation_during_refresh_keeps_rotated_tokens(self):
        client = self.saved_client()

        def rotate_and_cancel():
            client.cancel()
            return httpx.Response(200, json=self.refresh_payload())

        self.responses = [rotate_and_cancel]
        with self.assertRaisesRegex(LogikaAuthError, "скасовано"):
            client.refresh_access_token()
        self.assertEqual((client.access_token, client.refresh_token, client.xsrf_token),
                         ("new-access", "new-refresh", None))
        self.assertEqual(self.calls(), [("POST", "/auth/refresh_token")])

    def test_temporary_refresh_error_does_not_discard_existing_session(self):
        failures = [httpx.Response(code) for code in (400, 401, 403, 429, 503)] + [httpx.ConnectError("temporary")]
        for failure in failures:
            with self.subTest(failure=failure):
                self.requests.clear()
                self.responses = [httpx.Response(401), failure]
                client = self.saved_client()
                with self.assertRaises(Exception) as error:
                    client.get_group_schedule(77)
                self.assertNotIsInstance(error.exception, LogikaSessionExpired)
                self.assertNotIsInstance(error.exception, AssertionError)
                self.assertEqual(self.calls(), [("GET", "/schedule"), ("POST", "/auth/refresh_token")])
                self.assertEqual((client.access_token, client.refresh_token), ("old-access", "old-refresh"))
                self.responses = [httpx.Response(200, json={"content": [{"id": 102}], "last": True})]
                self.assertEqual(client.get_group_schedule(77), [{"id": 102}])

    def test_successive_refreshes_can_return_the_same_refresh_token(self):
        client = self.saved_client()
        for access in ("next-access", "later-access"):
            self.responses = [httpx.Response(200, json=self.refresh_payload(accessToken=access, refreshToken="old-refresh")),
                              httpx.Response(200, json={"token": "new-xsrf"})]
            client.refresh_access_token()
            self.assertEqual((client.access_token, client.refresh_token), (access, "old-refresh"))
        refresh_requests = [request for request in self.requests if request.url.path == "/auth/refresh_token"]
        self.assertEqual([json.loads(request.content) for request in refresh_requests],
                         [{"refreshToken": "old-refresh"}] * 2)


class LogikaSessionPersistenceTests(unittest.TestCase):
    def setUp(self):
        startup_state.reset()
        self.addCleanup(startup_state.reset)
        engine = create_engine("sqlite:///:memory:")
        self.addCleanup(engine.dispose)
        LogikaSettings.__table__.create(engine)
        self.sessions = sessionmaker(bind=engine)
        with self.sessions.begin() as db:
            settings = LogikaSettings(login="example", password="example", access_token="old-access",
                                      refresh_token="old-refresh", xsrf_token="old-xsrf",
                                      token_expires_at="2026-11-10T10:00:00", teacher_name="Teacher",
                                      teacher_id=22, auto_sync_enabled=1, auto_fetch_absents=0,
                                      last_sync_at="2026-11-09T12:00:00", last_sync_count=8)
            db.add(settings)
            db.flush()
            self.settings_id = settings.id

    @staticmethod
    def credentials(settings):
        return settings.access_token, settings.refresh_token, settings.xsrf_token

    def test_old_worker_cannot_restore_tokens_after_user_disconnects(self):
        with self.sessions() as db:
            settings = db.get(LogikaSettings, self.settings_id)
            session = LogikaSession(settings)
            self.assertTrue(session.save(db, None, rejected=True))
            with self.sessions.begin() as foreground:
                current = foreground.get(LogikaSettings, self.settings_id)
                current.login = current.password = None
            rotated = SimpleNamespace(access_token="new", refresh_token="new-r", xsrf_token="new-x")
            self.assertFalse(session.save(db, rotated))
            self.assertIsNone(settings.access_token)

    def test_only_current_session_can_publish_a_successful_read(self):
        with self.sessions() as db:
            session = LogikaSession(db.get(LogikaSettings, self.settings_id))
            startup_state.set('logika', 'error', 'network offline')
            session.note_success(db)
            self.assertEqual(startup_state.snapshot()['steps']['logika']['state'], 'done')
            with self.sessions.begin() as foreground:
                current = foreground.get(LogikaSettings, self.settings_id)
                current.login = current.password = current.access_token = None
            startup_state.set('logika', 'skipped', 'Logika не підключена')
            session.note_success(db)
            session.note_failure(db)
            self.assertEqual(startup_state.snapshot()['steps']['logika']['state'], 'skipped')

    def test_legacy_database_migration_adds_only_nullable_cooldown_timestamp(self):
        import database

        with create_engine("sqlite:///:memory:").connect() as connection:
            connection.execute(text("CREATE TABLE logika_settings (id INTEGER PRIMARY KEY, login VARCHAR)"))
            connection.execute(text("INSERT INTO logika_settings (id, login) VALUES (1, 'example')"))
            connection.commit()
            with patch.object(database, "engine", connection.engine):
                database.ensure_schema_migrations()
                database.ensure_schema_migrations()
            self.assertEqual({column["name"] for column in inspect(connection).get_columns("logika_settings")},
                             {"id", "login", "last_background_login_at"})
            self.assertEqual(tuple(connection.execute(text("SELECT * FROM logika_settings")).one()), (1, "example", None))

    def test_rejection_clears_only_session_and_records_standby_mode(self):
        with self.sessions() as db:
            settings = db.get(LogikaSettings, self.settings_id)
            old_session = LogikaSession(settings)
            self.assertTrue(old_session.save(db, None, rejected=True))
            self.assertFalse(old_session.save(db, None, rejected=True))
            self.assertEqual(self.credentials(settings), (None, None, None))
            self.assertIsNone(settings.token_expires_at)
            self.assertEqual(settings.last_error, LOGIKA_RECONNECT_MESSAGE)
            self.assertEqual((settings.login, settings.password), ("example", "example"))
            self.assertEqual((settings.teacher_name, settings.teacher_id), ("Teacher", 22))
            self.assertEqual((settings.auto_sync_enabled, settings.auto_fetch_absents), (1, 0))
            self.assertEqual((settings.last_sync_at, settings.last_sync_count), ("2026-11-09T12:00:00", 8))
            step = startup_state.snapshot()["steps"]["logika"]
            self.assertEqual(step["state"], "skipped")
            self.assertEqual(step["message"], LOGIKA_STANDBY_MESSAGE)

    def test_background_login_reservation_enforces_cooldown_atomically(self):
        now = 1_700_000_000
        with patch("services.logika_session.time", side_effect=lambda: now):
            with self.sessions() as db:
                settings = db.get(LogikaSettings, self.settings_id)
                active_session = LogikaSession(settings)
                # Поки є активний токен, фоновий вхід не резервується.
                self.assertFalse(active_session.reserve_background_login(db))
                self.assertTrue(active_session.save(db, None, rejected=True))
                self.assertTrue(active_session.reserve_background_login(db))
                self.assertFalse(active_session.reserve_background_login(db))
                now += BACKGROUND_LOGIN_COOLDOWN_SECONDS - 1
                self.assertFalse(active_session.reserve_background_login(db))
                now += 1
                self.assertTrue(active_session.reserve_background_login(db))

    def test_stale_rejection_and_refresh_cannot_replace_new_login(self):
        with self.sessions() as background:
            settings = background.get(LogikaSettings, self.settings_id)
            rejected, refreshed = LogikaSession(settings), LogikaSession(settings)
            with self.sessions.begin() as foreground:
                current = foreground.get(LogikaSettings, self.settings_id)
                current.access_token = "login-access"
                current.refresh_token = "login-refresh"
                current.xsrf_token = "login-xsrf"
                current.token_expires_at = "2026-11-11T10:00:00"
                current.last_error = None
            stale = SimpleNamespace(access_token="stale-access", refresh_token="stale-refresh", xsrf_token="old-xsrf",
                                    token_expires_at="2099-01-01T10:00:00")
            self.assertFalse(rejected.save(background, None, rejected=True))
            self.assertFalse(refreshed.save(background, stale))
            self.assertEqual(self.credentials(settings), ("login-access", "login-refresh", "login-xsrf"))
            self.assertEqual(settings.token_expires_at, "2026-11-11T10:00:00")
            self.assertIsNone(settings.last_error)

    def test_rotation_persists_refresh_only_change_and_defeats_old_rejection(self):
        with self.sessions() as db:
            settings = db.get(LogikaSettings, self.settings_id)
            old_session, active_session = LogikaSession(settings), LogikaSession(settings)
            rotated = SimpleNamespace(access_token="old-access", refresh_token="rotated", xsrf_token="old-xsrf",
                                      token_expires_at="2099-01-01T10:00:00")
            self.assertTrue(active_session.save(db, rotated))
            self.assertFalse(old_session.save(db, None, rejected=True))
            self.assertEqual(self.credentials(settings), ("old-access", "rotated", "old-xsrf"))
            self.assertEqual(settings.token_expires_at, "2099-01-01T10:00:00")
            self.assertIsNone(settings.last_error)

    def test_refreshed_session_survives_restart_without_password_login(self):
        expiry = (datetime.now(timezone.utc) + timedelta(hours=2)).replace(tzinfo=None).isoformat()
        rotated = SimpleNamespace(access_token="new-access", refresh_token="new-refresh", xsrf_token="new-xsrf",
                                  token_expires_at=expiry)
        with self.sessions() as db:
            settings = db.get(LogikaSettings, self.settings_id)
            self.assertTrue(LogikaSession(settings).save(db, rotated))
        requests = []
        def respond(request):
            requests.append(request)
            return httpx.Response(200, json={"content": [{"id": 101}], "last": True})
        http_client = httpx.Client
        with self.sessions() as restarted, \
             patch("logika_client.httpx.Client", side_effect=lambda **kwargs:
                   http_client(transport=httpx.MockTransport(respond), **kwargs)), \
             patch.object(LogikaClient, "authenticate", side_effect=AssertionError("Unexpected password login")) as login:
            settings = restarted.get(LogikaSettings, self.settings_id)
            self.assertEqual(settings.token_expires_at, expiry)
            client = LogikaClient(access_token=settings.access_token, refresh_token=settings.refresh_token,
                                  xsrf_token=settings.xsrf_token, token_expires_at=settings.token_expires_at)
            self.assertEqual(client.get_group_schedule(77), [{"id": 101}])
            login.assert_not_called()
        self.assertEqual([(r.method, r.url.path) for r in requests], [("GET", "/schedule")])
        self.assertEqual(requests[0].headers["Authorization"], "Bearer new-access")

    def test_restart_finishes_csrf_recovery_using_persisted_rotated_session(self):
        expiry = (datetime.now(timezone.utc) + timedelta(hours=2)).replace(tzinfo=None).isoformat()
        rotated = SimpleNamespace(access_token="new-access", refresh_token="new-refresh", xsrf_token=None,
                                  token_expires_at=expiry)
        with self.sessions() as db:
            settings = db.get(LogikaSettings, self.settings_id)
            self.assertTrue(LogikaSession(settings).save(db, rotated))
        requests = []
        def respond(request):
            requests.append(request)
            return httpx.Response(200, json={"token": "recovered-xsrf"} if request.url.path == "/csrf-token"
                                  else {"content": [{"id": 101}], "last": True})
        http_client = httpx.Client
        with self.sessions() as restarted, \
             patch("logika_client.httpx.Client", side_effect=lambda **kwargs:
                   http_client(transport=httpx.MockTransport(respond), **kwargs)), \
             patch.object(LogikaClient, "authenticate", side_effect=AssertionError("Unexpected password login")) as login:
            settings = restarted.get(LogikaSettings, self.settings_id)
            current = LogikaSession(settings)
            client = LogikaClient(access_token=settings.access_token, refresh_token=settings.refresh_token,
                                  xsrf_token=settings.xsrf_token, token_expires_at=settings.token_expires_at)
            self.assertEqual(client.get_group_schedule(77), [{"id": 101}])
            self.assertTrue(current.save(restarted, client))
            self.assertEqual(self.credentials(settings), ("new-access", "new-refresh", "recovered-xsrf"))
            self.assertEqual(settings.token_expires_at, expiry)
            login.assert_not_called()
        self.assertEqual([(r.method, r.url.path) for r in requests], [("GET", "/csrf-token"), ("GET", "/schedule")])
        self.assertTrue(all(r.headers["Authorization"] == "Bearer new-access" for r in requests))


if __name__ == "__main__":
    unittest.main()
