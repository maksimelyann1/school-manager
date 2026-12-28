import asyncio
import os
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
BACKEND_DIR = os.path.join(ROOT_DIR, "backend")
for p in (ROOT_DIR, BACKEND_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

from database import Base  # noqa: E402
from models import Group  # noqa: E402
from routers import groups as groups_router  # noqa: E402
from routers import messages as messages_router  # noqa: E402
import desktop_app  # noqa: E402


class _FakeStreamResponse:
    def __init__(self, headers, chunks):
        self.headers = headers
        self._chunks = chunks

    def raise_for_status(self):
        return None

    async def aiter_bytes(self, chunk_size=65536):
        for chunk in self._chunks:
            yield chunk

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _FakeAsyncClient:
    def __init__(self, response):
        self._response = response

    def stream(self, method, url):
        return self._response

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class ClipboardAndAvatarsTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
        Base.metadata.create_all(bind=self.engine)
        self.Session = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        self.db = self.Session()
        groups_router._avatar_missing_ids.clear()
        groups_router._avatar_missing_loaded = False
        groups_router._avatar_temp_retry_until.clear()

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    def test_import_url_rejects_html_webpage(self):
        """Посилання на звичайну HTML-сторінку не повинне імпортуватися як сміттєвий imported_file."""
        fake_response = _FakeStreamResponse(
            headers={"content-type": "text/html; charset=utf-8"},
            chunks=[b"<html><body>Hello</body></html>"],
        )
        with patch.object(messages_router.httpx, "AsyncClient", return_value=_FakeAsyncClient(fake_response)):
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(messages_router.import_url_file(
                    messages_router.ImportUrlRequest(url="https://example.com/lesson")
                ))
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn("веб-сторінку", ctx.exception.detail)

    def test_desktop_clipboard_prefers_text_over_incidental_image(self):
        """Якщо в буфері Windows є текст (наприклад, із Word/Excel), не імпортуємо побічне зображення."""
        fake_img = [{"filename": "clipboard_1.png", "type": "image/png", "size": 123}]
        with patch.object(desktop_app, "_read_windows_clipboard_file_paths", return_value=[]), \
                patch.object(desktop_app, "_read_windows_clipboard_text", return_value="Привіт, ось текст уроку"), \
                patch.object(desktop_app, "_import_clipboard_image_to_cache", return_value=fake_img) as mock_img:
            result_text_mode = desktop_app._import_clipboard_files_to_cache(prefer_text_over_image=True)
            self.assertEqual(result_text_mode["files"], [])
            mock_img.assert_not_called()

            result_files_only = desktop_app._import_clipboard_files_to_cache(prefer_text_over_image=False)
            self.assertEqual(result_files_only["files"], fake_img)
            mock_img.assert_called_once()

    def test_group_avatar_served_from_local_cache_without_telegram(self):
        """Якщо аватарка вже є в кеші на диску, ендпоінт миттєво віддає FileResponse без запиту в Telegram."""
        group = Group(name="Пайтон старт", telegram_id="-100123456789")
        self.db.add(group)
        self.db.commit()
        self.db.refresh(group)

        with tempfile.TemporaryDirectory() as tmpdir:
            avatar_dir = os.path.join(tmpdir, "group_avatars")
            os.makedirs(avatar_dir, exist_ok=True)
            avatar_file = os.path.join(avatar_dir, f"{group.id}.jpg")
            with open(avatar_file, "wb") as f:
                f.write(b"\xff\xd8\xff\xe0FAKEJPEG")

            with patch.object(groups_router, "ensure_runtime_data_dir", return_value=tmpdir):
                resp = asyncio.run(groups_router.get_group_avatar(group.id, refresh=False, db=self.db))
            self.assertEqual(resp.path, avatar_file)
            self.assertEqual(resp.media_type, "image/jpeg")

    def test_missing_avatar_persists_across_restarts_and_refresh_clears_cache(self):
        """Група без аватарки зберігається у missing.json, а refresh очищує кеш для оновлення."""
        group = Group(name="Без фото", telegram_id="-100999888777")
        self.db.add(group)
        self.db.commit()
        self.db.refresh(group)

        from types import SimpleNamespace
        fake_client = MagicMock()
        fake_client.get_chat = AsyncMock(return_value=MagicMock(photo=None))
        fake_manager = SimpleNamespace(is_connected=True, client=fake_client)

        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.object(groups_router, "ensure_runtime_data_dir", return_value=tmpdir), \
                    patch.object(groups_router, "pyrogram_manager", fake_manager):
                # 1-й запит: Telegram повертає photo=None -> 404 і запис у missing.json
                with self.assertRaises(HTTPException) as ctx1:
                    asyncio.run(groups_router.get_group_avatar(group.id, refresh=False, db=self.db))
                self.assertEqual(ctx1.exception.status_code, 404)
                self.assertEqual(fake_client.get_chat.await_count, 1)

                # Імітуємо перезапуск програми (скидаємо пам'ять, але missing.json на диску лишається)
                groups_router._avatar_missing_ids.clear()
                groups_router._avatar_missing_loaded = False
                with self.assertRaises(HTTPException) as ctx2:
                    asyncio.run(groups_router.get_group_avatar(group.id, refresh=False, db=self.db))
                self.assertEqual(ctx2.exception.status_code, 404)
                # Повторного запиту до Telegram НЕ було!
                self.assertEqual(fake_client.get_chat.await_count, 1)

                # Кнопка «Оновити аватарки» очищує кеш і missing.json
                res = asyncio.run(groups_router.refresh_group_avatars())
                self.assertTrue(res["success"])
                self.assertNotIn(group.id, groups_router._avatar_missing_ids)

    def test_cleanup_stale_import_cache_removes_only_old_files(self):
        """Автоочищення import_cache видаляє файли старші 14 днів і залишає свіжі."""
        import time
        import file_storage

        with tempfile.TemporaryDirectory() as tmpdir:
            old_file = os.path.join(tmpdir, "old_clip.png")
            fresh_file = os.path.join(tmpdir, "fresh_clip.png")
            with open(old_file, "wb") as f:
                f.write(b"old-data")
            with open(fresh_file, "wb") as f:
                f.write(b"fresh-data")
            old_mtime = time.time() - 20 * 24 * 3600
            os.utime(old_file, (old_mtime, old_mtime))

            with patch.object(file_storage, "IMPORT_CACHE_DIR", tmpdir):
                result = file_storage.cleanup_stale_import_cache(max_age_days=14)
            self.assertEqual(result["deleted_count"], 1)
            self.assertFalse(os.path.exists(old_file))
            self.assertTrue(os.path.exists(fresh_file))


if __name__ == "__main__":
    unittest.main()
