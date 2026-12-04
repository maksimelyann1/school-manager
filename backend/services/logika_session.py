"""Save updates only against the Logika session that made the request."""
import asyncio
from datetime import datetime
from time import time

from logika_client import LOGIKA_RECONNECT_MESSAGE
from models import LogikaSettings
from startup_state import startup_state


TOKEN_FIELDS = ("access_token", "refresh_token", "xsrf_token")
BACKGROUND_LOGIN_COOLDOWN_SECONDS = 90 * 60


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

    def reserve_background_login(self, db) -> bool:
        if not self.login or not self.password or self.tokens["access_token"] is not None:
            return False
        now = int(time())
        last = LogikaSettings.last_background_login_at
        changed = self._current(db).filter(last.is_(None) | (last <= now - BACKGROUND_LOGIN_COOLDOWN_SECONDS)).update(
            {"last_background_login_at": now}, synchronize_session=False)
        # Claim before starting the browser, including when authentication fails or the app exits.
        db.commit()
        return bool(changed)

    def note_success(self, db, message="Logika підключено, дані доступні"):
        # Only publish an observed read for the session still selected by the user.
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
            # Keep the shared Logika lock until the in-flight request stops.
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
        # A request already in flight must not overwrite a newer sign-in or logout.
        changed = self._current(db).update(updates, synchronize_session=False)
        db.commit()
        if changed:
            self.tokens = tokens
            self.expiry = expires
            if rejected:
                startup_state.fail("logika", LOGIKA_RECONNECT_MESSAGE, since_success=self._status_successes)
        return bool(changed)
