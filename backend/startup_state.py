"""Shared progress for the launcher thread and the local HTTP interface."""
from threading import Lock
from time import monotonic


class StartupState:
    def __init__(self):
        self._lock = Lock()
        self.reset()

    def reset(self):
        with self._lock:
            self._started = monotonic()
            self._steps = {
                "server": {"state": "pending", "message": "Підготовка програми"},
                "telegram": {"state": "pending", "message": "Telegram: перевірка підключення"},
                "logika": {"state": "pending", "message": "Logika: перевірка синхронізації"},
            }
            self._successes = {key: 0 for key in self._steps}

    def set(self, key, state, message, *, since_success=None):
        with self._lock:
            # Не перекриваємо новіший успішний стан застарілою фоновою подією.
            if since_success is not None and self._successes.get(key, 0) != since_success:
                return self._successes.get(key, 0)
            self._steps[key] = {"state": state, "message": message}
            if state == "done":
                self._successes[key] = self._successes.get(key, 0) + 1
            return self._successes.get(key, 0)

    def success_count(self, key):
        with self._lock:
            return self._successes.get(key, 0)

    def fail(self, key, message, *, since_success=None):
        with self._lock:
            if since_success is not None and self._successes.get(key, 0) != since_success:
                return
            self._steps[key] = {"state": "error", "message": message}

    def snapshot(self):
        with self._lock:
            steps = {key: dict(value) for key, value in self._steps.items()}
            return {
                "steps": steps,
                "ready": steps["server"]["state"] == "done",
                "finished": all(s["state"] not in {"pending", "running"} for s in steps.values()),
                "elapsed_seconds": round(monotonic() - self._started, 1),
            }


startup_state = StartupState()
