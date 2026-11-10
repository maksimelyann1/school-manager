"""Save updates only against the Logika session that made the request."""
from datetime import datetime
from time import time

from logika_client import LOGIKA_RECONNECT_MESSAGE
from models import LogikaSettings


TOKEN_FIELDS = ("access_token", "refresh_token", "xsrf_token")
BACKGROUND_LOGIN_COOLDOWN_SECONDS = 90 * 60


class LogikaSession:
    def __init__(self, settings: LogikaSettings):
        self.id = settings.id
        self.login = settings.login
        self.password = settings.password
        self.tokens = {name: getattr(settings, name) for name in TOKEN_FIELDS}
        self.expiry = settings.token_expires_at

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
        return bool(changed)
