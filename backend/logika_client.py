import json
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
import httpx
from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By
import time
import threading
from uuid import uuid4

LOGIKA_BACKOFFICE_URL = "https://backoffice.logikaschool.com.ua/"
LOGIKA_API_URL = "https://api.logikaschool.com.ua"

DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Origin": "https://backoffice.logikaschool.com.ua",
    "Referer": "https://backoffice.logikaschool.com.ua/",
    "Accept": "application/json, text/plain, */*",
}


def parse_attendance(records, schedule_id):
    """Перевіряє журнал конкретного заняття та прибирає дублікати учнів."""
    if not isinstance(records, list):
        raise ValueError("Logika повернула некоректний журнал відвідування")
    students = {}
    for record in records:
        if not isinstance(record, dict) or str(record.get("scheduleId")) != str(schedule_id):
            raise ValueError("Журнал Logika містить відвідування іншого заняття або не має ID заняття")
        student = record.get("studentId")
        if not isinstance(student, dict) or not student.get("key"):
            raise ValueError("У журналі Logika не вдалося визначити учня")
        key = str(student["key"])
        state = str(record.get("state") or "").strip().upper()
        if key in students and students[key]["state"] != state:
            raise ValueError("У журналі Logika суперечливі відмітки одного учня")
        students[key] = {**record, "state": state}
    return list(students.values())


def absent_student_names(records):
    return [name for record in records if record["state"] in {"ABSENT", "MISSED"}
            if (name := str(record["studentId"].get("value") or "").strip())]


def _member_display_name(member: dict) -> str:
    """Повертає читабельне ім'я учня зі складу групи Logika."""
    for key in ("fullName", "studentName", "name"):
        val = str(member.get(key) or "").strip()
        if val:
            return val
    last_name = str(member.get("lastName") or "").strip()
    first_name = str(member.get("firstName") or "").strip()
    combined = " ".join(part for part in (last_name, first_name) if part).strip()
    if combined:
        return combined
    student = member.get("student")
    if isinstance(student, dict):
        for key in ("fullName", "name"):
            val = str(student.get(key) or "").strip()
            if val:
                return val
        s_last = str(student.get("lastName") or "").strip()
        s_first = str(student.get("firstName") or "").strip()
        return " ".join(part for part in (s_last, s_first) if part).strip()
    return ""


def live_lesson_attendance(records, members, group_id, lesson_date):
    """Оперативно визначає присутніх і відсутніх прямо під час поточного уроку."""
    if not isinstance(members, list):
        raise ValueError("Logika повернула некоректний склад групи")
    included_order: list[str] = []
    member_names: dict[str, str] = {}
    excluded_count = 0
    seen: set[str] = set()
    for member in members:
        if not isinstance(member, dict) or str(member.get('groupId')) != str(group_id) or not member.get('studentId'):
            raise ValueError("Не вдалося перевірити склад потрібної групи Logika")
        identity = str(member['studentId'])
        if identity in seen:
            continue
        seen.add(identity)
        value = member.get('status')
        if not isinstance(value, dict):
            raise ValueError("Не вдалося визначити статус учня в групі Logika")
        state = str(value.get('status') or '').upper()
        if state not in {'ACTIVE', 'EXPELLED', 'TRANSFERRED', 'DIDNT_BUY', 'GRADUATE'}:
            raise ValueError("У Logika невідомий статус учня в групі")
        changed = value.get('statusUpdateDate')
        try:
            exit_date = datetime.fromisoformat(changed.replace('Z', '+00:00')).date() if changed else None
        except (ValueError, AttributeError):
            raise ValueError("У Logika некоректна дата зміни статусу учня")
        inactive = state != 'ACTIVE' and (exit_date is None or exit_date <= lesson_date)
        if inactive:
            excluded_count += 1
        else:
            included_order.append(identity)
            member_names[identity] = _member_display_name(member)

    record_by_student = {str(record['studentId']['key']): record for record in records}
    present: list[str] = []
    absent: list[str] = []
    for identity in included_order:
        record = record_by_student.get(identity)
        name = ""
        if record:
            name = str(record['studentId'].get('value') or "").strip()
        if not name:
            name = member_names.get(identity, "")
        if not name:
            continue
        if record and record.get("state") == "PRESENT":
            present.append(name)
        else:
            absent.append(name)

    return {
        "total": len(present) + len(absent),
        "present": present,
        "absent": absent,
        "excluded_count": excluded_count,
    }


def group_lesson_attendance(records, members, group_id, lesson_date):
    """Exclude inactive group memberships, retaining attendance before their exit date."""
    if not isinstance(members, list):
        raise ValueError("Logika повернула некоректний склад групи")
    included, excluded, seen = set(), set(), set()
    for member in members:
        if not isinstance(member, dict) or str(member.get('groupId')) != str(group_id) or not member.get('studentId'):
            raise ValueError("Не вдалося перевірити склад потрібної групи Logika")
        identity = str(member['studentId'])
        if identity in seen:
            raise ValueError("У складі групи Logika є повторні записи учня")
        seen.add(identity)
        value = member.get('status')
        if not isinstance(value, dict):
            raise ValueError("Не вдалося визначити статус учня в групі Logika")
        state = str(value.get('status') or '').upper()
        if state not in {'ACTIVE', 'EXPELLED', 'TRANSFERRED', 'DIDNT_BUY', 'GRADUATE'}:
            raise ValueError("У Logika невідомий статус учня в групі")
        changed = value.get('statusUpdateDate')
        try:
            exit_date = datetime.fromisoformat(changed.replace('Z', '+00:00')).date() if changed else None
        except (ValueError, AttributeError):
            raise ValueError("У Logika некоректна дата зміни статусу учня")
        inactive = state != 'ACTIVE' and (exit_date is None or exit_date <= lesson_date)
        (excluded if inactive else included).add(identity)
    if any(str(record['studentId']['key']) not in seen for record in records):
        raise ValueError("Журнал Logika містить учня поза перевіреним складом групи")
    filtered = [record for record in records if str(record['studentId']['key']) in included]
    if {str(record['studentId']['key']) for record in filtered} != included:
        raise ValueError(f"У Logika немає повного журналу учнів цього заняття: "
                         f"активних учнів {len(included)}, відміток {len(filtered)}")
    return filtered, len(excluded)


class LogikaAuthError(Exception):
    """Помилка авторизації Logika."""
    pass


LOGIKA_STANDBY_MESSAGE = "Сесія в браузері • Доступ відновиться автоматично перед автозвітом"
LOGIKA_RECONNECT_MESSAGE = (
    "Сесію Logika зараз зайнято іншим входом (наприклад, у браузері). "
    "Програма автоматично відновить доступ перед автозвітом або натисніть «Відновити зараз» у налаштуваннях."
)


class LogikaSessionExpired(LogikaAuthError):
    def __init__(self, reason: str = "missing_token"):
        super().__init__(LOGIKA_RECONNECT_MESSAGE)
        self.reason = reason


class _IncompleteSchedule(ValueError):
    def __init__(self, message: str, total: Optional[int]):
        super().__init__(f"{message}; не вдалося завантажити всі заняття")
        self.total = total


class LogikaClient:
    def __init__(
        self,
        login: Optional[str] = None,
        password: Optional[str] = None,
        access_token: Optional[str] = None,
        refresh_token: Optional[str] = None,
        xsrf_token: Optional[str] = None,
        token_expires_at: Optional[str] = None,
    ):
        self.login_user = login
        self.password = password
        self.access_token = access_token
        self.refresh_token = refresh_token
        self.xsrf_token = xsrf_token
        self.token_expires_at = token_expires_at
        self._cancelled = threading.Event()

    def cancel(self):
        self._cancelled.set()

    def _check_cancelled(self):
        if self._cancelled.is_set():
            raise LogikaAuthError("Операцію Logika скасовано")

    def authenticate(self) -> Dict[str, Any]:
        """Виконує вхід через фоновий браузер для безпечного проходження шифрування та отримання токенів."""
        self._check_cancelled()
        if not self.login_user or not self.password:
            raise LogikaAuthError("Логін або пароль не вказані")

        opts = Options()
        opts.add_argument("--headless=new")
        opts.add_argument("--window-size=1920,1080")
        opts.add_argument("--disable-gpu")
        opts.add_argument("--no-sandbox")
        opts.add_argument("--disable-dev-shm-usage")
        opts.add_argument(f"--user-agent={DEFAULT_HEADERS['User-Agent']}")

        driver = None
        try:
            driver = webdriver.Chrome(options=opts)
            driver.set_page_load_timeout(25)
            driver.get(LOGIKA_BACKOFFICE_URL)

            # Чекаємо появу форми входу з урахуванням повільного інтернету та скасування.
            login_input = pass_input = submit_btn = None
            form_deadline = time.monotonic() + 15.0
            while time.monotonic() < form_deadline:
                self._check_cancelled()
                try:
                    login_input = driver.find_element(By.ID, "login")
                    pass_input = driver.find_element(By.ID, "password")
                    submit_btn = driver.find_element(By.CSS_SELECTOR, "button[type='submit']")
                    break
                except Exception:
                    time.sleep(0.25)

            if not (login_input and pass_input and submit_btn):
                raise LogikaAuthError("Не вдалося завантажити форму входу Logika")

            self._check_cancelled()
            login_input.clear()
            login_input.send_keys(self.login_user)
            pass_input.clear()
            pass_input.send_keys(self.password)
            submit_btn.click()

            # Чекаємо збереження токенів у localStorage або явну помилку авторизації.
            token = refresh_tok = xsrf = exp_date = None
            token_deadline = time.monotonic() + 15.0
            auth_error_seen_at = None
            while time.monotonic() < token_deadline:
                self._check_cancelled()
                token = driver.execute_script("return localStorage.getItem('LOGIKA_ACCESS_TOKEN');")
                refresh_tok = driver.execute_script("return localStorage.getItem('LOGIKA_REFRESH_TOKEN');")
                xsrf = driver.execute_script("return localStorage.getItem('LOGIKA_X-XSRF-TOKEN');")
                exp_date = driver.execute_script("return localStorage.getItem('LOGIKA_ACCESS_TOKEN_EXPIRATION_DATE');")
                if token and refresh_tok:
                    break

                cur_url = driver.current_url or ""
                if "/login" in cur_url:
                    try:
                        body_text = driver.find_element(By.TAG_NAME, "body").text
                    except Exception:
                        body_text = ""
                    lower_text = body_text.lower()
                    if "bad credentials" in lower_text or "невірний" in lower_text or "неправильний" in lower_text:
                        raise LogikaAuthError("Невірний логін або пароль")
                    if "error" in lower_text:
                        auth_error_seen_at = auth_error_seen_at or time.monotonic()
                        if time.monotonic() - auth_error_seen_at >= 2.0:
                            raise LogikaAuthError("Невірний логін або пароль")

                time.sleep(0.25)

            self._check_cancelled()
            if not token:
                if "/login" in (driver.current_url or ""):
                    raise LogikaAuthError("Не вдалося авторизуватися в Logika")
                raise LogikaAuthError("Токен авторизації не знайдено після входу")

            self.access_token = token
            self.refresh_token = refresh_tok
            self.xsrf_token = xsrf
            self.token_expires_at = exp_date

            return {
                "access_token": token,
                "refresh_token": refresh_tok,
                "xsrf_token": xsrf,
                "token_expires_at": exp_date,
            }
        finally:
            if driver:
                try:
                    driver.quit()
                except Exception:
                    pass

    def _get_http_client(self, *, include_csrf=False) -> httpx.Client:
        headers = dict(DEFAULT_HEADERS)
        headers["Request-Id"] = str(uuid4())
        if self.access_token:
            headers["Authorization"] = f"Bearer {self.access_token}"
        if include_csrf and self.xsrf_token:
            headers["X-XSRF-TOKEN"] = self.xsrf_token
        return httpx.Client(headers=headers, timeout=25.0)

    def _refresh_csrf_token(self):
        with self._get_http_client() as client:
            response = client.get(f"{LOGIKA_API_URL}/csrf-token")
        self._check_cancelled()
        response.raise_for_status()
        try:
            data = response.json()
        except ValueError:
            data = None
        token = data.get("token") if isinstance(data, dict) else None
        if not isinstance(token, str) or not token.strip():
            raise RuntimeError("Logika повернула некоректний захисний токен сесії")
        self.xsrf_token = token

    def access_expiry(self) -> Optional[datetime]:
        try:
            expiry = datetime.fromisoformat(self.token_expires_at.replace("Z", "+00:00"))
        except (ValueError, TypeError, AttributeError):
            return None
        if expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=timezone.utc)
        return expiry

    def _access_expired(self):
        expiry = self.access_expiry()
        return expiry is not None and expiry <= datetime.now(timezone.utc)

    def refresh_access_token(self) -> Dict[str, Any]:
        """Продовжує існуючу сесію без запуску входу з паролем."""
        self._check_cancelled()
        if not self.refresh_token:
            raise LogikaSessionExpired()
        with self._get_http_client(include_csrf=True) as client:
            resp = client.post(f"{LOGIKA_API_URL}/auth/refresh_token",
                               json={"refreshToken": self.refresh_token})
        if resp.status_code in (400, 401, 403):
            try:
                error = resp.json()
            except ValueError:
                error = None
            if isinstance(error, dict) and error.get("messageCode") == "invalid_refresh_token":
                raise LogikaSessionExpired("invalid_refresh_token")
        resp.raise_for_status()
        try:
            data = resp.json()
        except ValueError:
            data = None
        access_token = data.get("accessToken") if isinstance(data, dict) else None
        if isinstance(data, dict) and data.get("isActive") is False:
            raise LogikaSessionExpired("inactive")
        refresh_token = data.get("refreshToken") if isinstance(data, dict) else None
        if (not isinstance(access_token, str) or not access_token.strip()
                or not isinstance(refresh_token, str) or not refresh_token.strip()
                or data.get("isActive") is not True):
            raise RuntimeError("Logika повернула некоректну відповідь під час оновлення сесії")
        # Refresh rotation has already happened on the server. Keep it even if
        # the separate CSRF request fails, so the next request can finish recovery.
        self.access_token = access_token
        self.refresh_token = refresh_token
        self.token_expires_at = data.get("expirationDate") if isinstance(data.get("expirationDate"), str) else None
        self.xsrf_token = None
        # Even a cancelled caller must save the pair the server has just rotated.
        self._check_cancelled()
        self._refresh_csrf_token()
        return {"access_token": self.access_token, "refresh_token": self.refresh_token,
                "xsrf_token": self.xsrf_token, "token_expires_at": self.token_expires_at}

    def _authorized_request(self, method: str, url: str, **kwargs) -> httpx.Response:
        """Виконує HTTP-запит з автоматичним оновленням токену при 401."""
        self._check_cancelled()
        if not self.access_token:
            raise LogikaSessionExpired()

        refreshed = False
        if self._access_expired():
            self.refresh_access_token()
            refreshed = True
        elif not self.xsrf_token:
            try:
                self._refresh_csrf_token()
            except httpx.HTTPStatusError as error:
                if error.response.status_code != 401:
                    raise
                self.refresh_access_token()
                refreshed = True

        include_csrf = method.upper() not in {"GET", "HEAD", "OPTIONS"}
        with self._get_http_client(include_csrf=include_csrf) as client:
            resp = client.request(method, url, **kwargs)
        self._check_cancelled()
        if resp.status_code == 401:
            if not refreshed:
                self.refresh_access_token()
                with self._get_http_client(include_csrf=include_csrf) as retry_client:
                    resp = retry_client.request(method, url, **kwargs)
                self._check_cancelled()
            if resp.status_code == 401:
                # A data endpoint cannot tell us whether the refresh token is valid.
                resp.raise_for_status()
        return resp

    def get_schedule(
        self,
        page: int = 0,
        size: int = 100,
        teacher_id: Optional[int] = None,
        status: str = "ACTIVE",
        active: Optional[bool] = True,
        is_start_day_now: bool = True,
        content_types: Optional[str] = None,
        all_pages: bool = False,
    ) -> List[Dict[str, Any]]:
        """Отримує список уроків викладача."""
        params = {
            "page": page,
            "size": size,
            "status": status,
            "isStartDayNow": "true" if is_start_day_now else "false",
            "deleted": "false",
        }
        if active is not None:
            params["active"] = "true" if active else "false"
        if content_types:
            params["type"] = content_types
        if teacher_id:
            params["currentEmployeeId"] = teacher_id
        if not all_pages:
            return self._read_teacher_schedule_page(params)["content"]
        try:
            return self._collect_teacher_schedule(params)
        except _IncompleteSchedule as error:
            if page != 0 or error.total is None:
                raise
            # Retry from the beginning with stable ordering and fewer page boundaries.
            # The server can cap size; the retry must still account for every lesson.
            retry = {**params, "size": max(size, min(error.total, 1000)),
                     "sort": ["start,asc", "id,asc"]}
            return self._collect_teacher_schedule(retry, expected_total=error.total)

    def _read_teacher_schedule_page(self, params):
        resp = self._authorized_request("GET", f"{LOGIKA_API_URL}/schedule", params=params)
        if resp.status_code != 200:
            raise Exception(f"Не вдалося отримати розклад: HTTP {resp.status_code} {resp.text[:200]}")
        data = resp.json()
        if not isinstance(data, dict) or not isinstance(data.get("content"), list):
            raise ValueError("Logika повернула некоректну сторінку розкладу")
        return data

    def _collect_teacher_schedule(self, params, expected_total=None):
        first_page = params["page"]
        page = first_page
        lessons = {}
        while True:
            data = self._read_teacher_schedule_page({**params, "page": page})
            items = data["content"]
            total = data.get("totalElements")
            if type(total) is int and total >= 0 and first_page == 0:
                if expected_total is None:
                    expected_total = total
                elif total != expected_total:
                    raise _IncompleteSchedule("Кількість занять у розкладі Logika змінилася", total)
            number = data.get("number")
            if type(number) is int and number != page:
                raise _IncompleteSchedule("Logika повторює сторінку розкладу", expected_total)

            previous_count = len(lessons)
            for item in items:
                identity = item.get("id") if isinstance(item, dict) else None
                if type(identity) not in (str, int) or not str(identity).strip():
                    raise _IncompleteSchedule("Logika повернула заняття без ідентифікатора", expected_total)
                lessons.setdefault(str(identity), item)
            added = len(lessons) - previous_count
            if items and (not added or (added < len(items) and expected_total is None)):
                raise _IncompleteSchedule("Logika повторює сторінку розкладу", expected_total)

            total_pages = data.get("totalPages")
            last = data.get("last")
            has_page_count = type(total_pages) is int
            more_pages = has_page_count and page + 1 < total_pages
            if (not items and (last is False or more_pages)) or (last is True and more_pages):
                raise _IncompleteSchedule("Logika пропустила сторінку розкладу", expected_total)
            implicit_end = (len(lessons) == expected_total if expected_total is not None
                            else len(items) < params["size"])
            if (not items or last is True or (has_page_count and not more_pages)
                    or (last is not False and not has_page_count and implicit_end)):
                if expected_total is not None and len(lessons) != expected_total:
                    raise _IncompleteSchedule("Logika повернула неповний розклад", expected_total)
                return list(lessons.values())
            page += 1

    def get_group_schedule(self, group_id: int) -> List[Dict[str, Any]]:
        """Отримує повний розклад усіх уроків для конкретної групи."""
        lessons = []
        seen_ids = set()
        page = 0
        while True:
            resp = self._authorized_request(
                "GET", f"{LOGIKA_API_URL}/schedule",
                params={"groupId": group_id, "page": page, "size": 100},
            )
            if resp.status_code != 200:
                raise Exception(f"Не вдалося отримати розклад групи: HTTP {resp.status_code}")
            data = resp.json()
            items = data.get("content", [])
            if not items:
                break
            ids = {item.get("id") for item in items if item.get("id") is not None}
            if page and ids and ids.issubset(seen_ids):
                raise Exception("Logika повторює сторінку розкладу; не вдалося завантажити всі заняття")
            seen_ids.update(ids)
            lessons.extend(items)
            total_pages = data.get("totalPages")
            if data.get("last") is True or (isinstance(total_pages, int) and page + 1 >= total_pages):
                break
            if data.get("last") is not False and total_pages is None and len(items) < 100:
                break
            page += 1
        return lessons

    def get_attendance(self, schedule_id: int) -> List[Dict[str, Any]]:
        """Отримує журнал відвідуваності уроку."""
        resp = self._authorized_request(
            "GET",
            f"{LOGIKA_API_URL}/attendance",
            params={"scheduleId": schedule_id},
        )
        if resp.status_code != 200:
            raise Exception(f"Не вдалося отримати журнал уроку {schedule_id}: HTTP {resp.status_code}")
        return parse_attendance(resp.json(), schedule_id)

    def get_group_students(self, group_id: int) -> List[Dict[str, Any]]:
        response = self._authorized_request('GET', f'{LOGIKA_API_URL}/groups/{group_id}/students/all')
        if response.status_code != 200:
            raise Exception(f'Не вдалося перевірити склад групи Logika: HTTP {response.status_code}')
        values = response.json()
        if not isinstance(values, list):
            raise ValueError('Logika повернула некоректний склад групи')
        return values

    def get_absent_students(self, schedule_id: int, *, group_id: int, lesson_date) -> List[str]:
        """Повертає список імен учнів, які були відсутні на уроці."""
        records, _ = group_lesson_attendance(self.get_attendance(schedule_id),
            self.get_group_students(group_id), group_id, lesson_date)
        return absent_student_names(records)

    def get_live_attendance(self, schedule_id: int, *, group_id: int, lesson_date) -> Dict[str, Any]:
        """Оперативна перевірка присутніх і відсутніх під час поточного уроку."""
        return live_lesson_attendance(
            self.get_attendance(schedule_id),
            self.get_group_students(group_id),
            group_id,
            lesson_date,
        )
