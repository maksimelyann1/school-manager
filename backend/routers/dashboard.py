from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session
from datetime import datetime
from typing import List

from database import get_db
from models import Group, AutoMessage, LogikaSettings, ParentReportLesson
from schemas import DashboardStatsResponse
from routers.parents_report import (
    _active_extra_makeup_students,
    _collect_pending,
    _get_or_create_settings,
    _normalize_day,
    _normalize_time,
    _parse_iso_datetime,
    _telegram_group_for_lesson,
    KYIV_TZ,
    WEEKDAY_MAP,
    _lesson_schedule_context,
    _lesson_date_is_closed,
    _blocking_report_run,
    _manual_report_runs,
    _logika_slots_for_lesson,
    _slot_to_schedule_context,
)
from datetime import time as dt_time, timedelta
from pyrogram_client import pyrogram_manager
from routers.auto_messages import _next_target_datetime

router = APIRouter(prefix="/dashboard", tags=["Дашборд"])

def get_time_left_str(target_dt: datetime) -> str:
    now = datetime.now(target_dt.tzinfo)
    diff = target_dt - now
    if diff.total_seconds() <= 0:
        return "Очікує відправки"

    # Рахуємо календарні дні, щоб завтрашній час (< 24 год) не підписувався як «сьогодні»
    calendar_days = (target_dt.date() - now.date()).days
    total_minutes = max(1, int(diff.total_seconds() // 60))
    hours = total_minutes // 60
    minutes = total_minutes % 60

    if calendar_days <= 0:
        if hours == 0:
            return f"через {minutes} хв"
        return f"сьогодні о {target_dt.strftime('%H:%M')} (через {hours} год)"
    if calendar_days == 1:
        return f"завтра о {target_dt.strftime('%H:%M')}"
    return f"через {calendar_days} дн. о {target_dt.strftime('%H:%M')}"

def _format_lesson_countdown(target_dt: datetime, now_dt: datetime) -> str:
    """Короткий текст зворотного відліку для сьогоднішніх уроків."""
    diff_seconds = int((target_dt - now_dt).total_seconds())
    if diff_seconds <= 0:
        return "зараз"
    total_minutes = max(1, (diff_seconds + 59) // 60)
    hours, minutes = divmod(total_minutes, 60)
    if hours == 0:
        return f"через {minutes} хв"
    if minutes == 0:
        return f"через {hours} год"
    return f"через {hours} год {minutes} хв"


def _collect_today_lessons(db: Session, p_settings) -> list[dict]:
    """Збирає список сьогоднішніх уроків із локального розкладу (з урахуванням перенесень)."""
    now_kyiv = datetime.now(KYIV_TZ)
    today = now_kyiv.date()
    today_iso = today.isoformat()
    default_duration = (p_settings.default_duration_minutes if p_settings else 90) or 90
    all_lessons = db.query(ParentReportLesson).order_by(
        ParentReportLesson.row_order,
        ParentReportLesson.start_time,
    ).all()

    items = []
    for lesson in all_lessons:
        duration = lesson.duration_minutes or default_duration
        postponed_start = _parse_iso_datetime(getattr(lesson, "postponed_start_at", None))
        slots = _logika_slots_for_lesson(db, lesson)
        occurrences: list[tuple[datetime, datetime, bool, str, str]] = []

        if slots:
            # Якщо є реальний розклад із Logika — беремо всі сьогоднішні заняття цієї групи з платформи
            for slot in slots:
                if slot.lesson_date != today_iso:
                    continue
                s_dt = _parse_iso_datetime(slot.start_at)
                if not s_dt:
                    continue
                e_dt = _parse_iso_datetime(slot.end_at) or (s_dt + timedelta(minutes=slot.duration_minutes or duration))
                occurrences.append((
                    s_dt,
                    e_dt,
                    False,
                    slot.lesson_code or lesson.lesson_code or "",
                    slot.lesson_title or lesson.lesson_title or lesson.topic or "",
                ))
            if postponed_start and postponed_start.date() == today and not any(o[0] == postponed_start for o in occurrences):
                occurrences.append((
                    postponed_start,
                    postponed_start + timedelta(minutes=duration),
                    True,
                    lesson.lesson_code or "",
                    lesson.lesson_title or lesson.topic or "",
                ))
        else:
            is_postponed = False
            start_dt = None

            if postponed_start:
                if postponed_start.date() == today:
                    start_dt = postponed_start
                    is_postponed = True
                elif (getattr(lesson, "postponed_from_date", None) or "").strip() == today_iso:
                    # Урок перенесено із сьогодні на іншу дату — не дублюємо його сьогодні
                    continue

            if start_dt is None:
                day_key = _normalize_day(lesson.day or "")
                weekday = WEEKDAY_MAP.get(day_key)
                if weekday != today.weekday():
                    continue
                start_time_str = _normalize_time(lesson.start_time or "")
                try:
                    hour, minute = [int(part) for part in start_time_str.split(":", 1)]
                except Exception:
                    continue
                start_dt = datetime.combine(today, dt_time(hour, minute), tzinfo=KYIV_TZ)

            occurrences.append((
                start_dt,
                start_dt + timedelta(minutes=duration),
                is_postponed,
                lesson.lesson_code or "",
                lesson.lesson_title or lesson.topic or "",
            ))

        if not occurrences:
            continue

        delivery = _blocking_report_run(db, lesson, today)
        report_sent = bool(
            _lesson_date_is_closed(lesson, today)
            or (delivery and delivery.status == "success")
        )
        tg = _telegram_group_for_lesson(db, lesson)
        for start_dt, end_dt, is_postponed, occ_code, occ_title in occurrences:
            if now_kyiv < start_dt:
                status = "upcoming"
                time_left = _format_lesson_countdown(start_dt, now_kyiv)
            elif now_kyiv < end_dt:
                status = "in_progress"
                time_left = f"до {end_dt.strftime('%H:%M')}"
            else:
                status = "finished"
                time_left = f"завершився о {end_dt.strftime('%H:%M')}"

            items.append({
                "lesson_id": lesson.id,
                "group_name": lesson.group_name or "",
                "course": lesson.course or "",
                "lesson_code": occ_code,
                "lesson_title": occ_title,
                "start_time": start_dt.strftime("%H:%M"),
                "end_time": end_dt.strftime("%H:%M"),
                "start_at": start_dt.isoformat(),
                "end_at": end_dt.isoformat(),
                "status": status,
                "time_left": time_left,
                "is_paused": bool(lesson.is_paused),
                "is_postponed": is_postponed,
                "report_sent": report_sent,
                "telegram_group_id": tg.id if tg else None,
                "telegram_group_name": tg.name if tg else "",
                "mapping_ready": bool(tg),
                "lesson_run_date": today_iso,
                "extra_makeup_students": _active_extra_makeup_students(lesson, today),
                "has_logika": bool(lesson.logika_group_id),
            })

    items.sort(key=lambda entry: entry["start_at"])
    return items


@router.get("/stats", response_model=DashboardStatsResponse)
def get_dashboard_stats(db: Session = Depends(get_db)):
    """Отримати статистику для дашборду"""
    
    # 1. Загальна кількість груп
    total_groups = db.query(Group).count()
    
    # 2. Статус підключення
    is_connected = pyrogram_manager.is_connected
    
    # 3. Аналіз розкладу повідомлень
    auto_msgs = db.query(AutoMessage).filter(AutoMessage.is_active == 1).all()
    
    now = datetime.now()
    upcoming_list = []
    today_count = 0
    
    for am in auto_msgs:
        group = db.query(Group).filter(Group.id == am.group_id).first()
        if not group: continue
        
        target_datetime = _next_target_datetime(am)
        if not target_datetime:
            continue
        
        # Якщо час сьогодні вже минув, воно заплановане на наступний тиждень
        # Рахуємо скільки повідомлень на "сьогодні" (від сьогоднішньої опівночі до завтрашньої)
        # Оскільки target_datetime завжди в майбутньому (або зараз), то якщо days_ahead == 0 і воно не перенеслось на тиждень,
        # це означає, що воно сьогодні в майбутньому
        if target_datetime.date() == now.date():
            today_count += 1
            
        upcoming_list.append({
            "id": am.id,
            "group_id": group.id,
            "group_name": group.name,
            "message": am.message,
            "target_datetime": target_datetime,
            "time_left": get_time_left_str(target_datetime)
        })
        
    # Сортуємо за найближчим часом відправки
    upcoming_list.sort(key=lambda x: x["target_datetime"])
    
    # Беремо топ 10 для відмальовки
    top_upcoming = upcoming_list[:10]
    
    # Конвертуємо datetime в ISO рядок для схеми
    result_upcoming = []
    for item in top_upcoming:
        item_copy = item.copy()
        item_copy["target_datetime"] = item["target_datetime"].isoformat()
        result_upcoming.append(item_copy)
        
    # 4. Інформація про Logika та Звіти
    l_settings = db.query(LogikaSettings).first()
    logika_configured = bool(l_settings and l_settings.login and l_settings.password)
    logika_connected = bool(logika_configured and l_settings.access_token)
    logika_standby = bool(logika_configured and not l_settings.access_token)
    logika_teacher_name = l_settings.teacher_name if l_settings else None
    logika_login = l_settings.login if l_settings else None

    # Звіти батькам
    p_settings = _get_or_create_settings(db)
    auto_reports_on = bool(p_settings.auto_reports_enabled)
    delay_min = p_settings.report_delay_minutes if p_settings.report_delay_minutes is not None else 10

    # Звіти, які потребують відправки
    raw_pending = _collect_pending(db, p_settings, include_report_delay=False)
    pending_items = []
    for item in raw_pending:
        pending_items.append({
            "id": item.get("id"),
            "group_name": item.get("group_name") or "",
            "telegram_group_name": item.get("telegram_group_name") or "",
            "mapping_ready": bool(item.get("mapping_ready")),
            "lesson_title": item.get("lesson_title") or "",
            "lesson_code": item.get("lesson_code") or "",
            "lesson_count": str(item.get("lesson_count") or ""),
            "lesson_date": str(item.get("lesson_date") or ""),
            "start_time": item.get("start_time") or "",
            "absents": item.get("absents") or "",
            "extra_makeup_students": item.get("extra_makeup_students") or "",
            "lesson_run_date": item.get("lesson_run_date") or "",
            "manual_required": bool(item.get("manual_required")),
            "manual_reason": item.get("manual_reason") or "",
        })

    # Найближчий автозвіт
    next_auto = None
    if auto_reports_on:
        now_kyiv = datetime.now(KYIV_TZ)
        upcoming_reports = []
        all_lessons = db.query(ParentReportLesson).all()
        manual_dates = {(run.lesson_id, run.lesson_date) for run in _manual_report_runs(db)}
        for l in all_lessons:
            if l.is_paused:
                continue
            cand_start = None
            cand_report_time = None
            cand_code = l.lesson_code or ""
            cand_title = l.lesson_title or ""
            slots = _logika_slots_for_lesson(db, l)
            if slots:
                for slot in slots:
                    ctx = _slot_to_schedule_context(slot, p_settings, include_report_delay=True)
                    if not ctx:
                        continue
                    if (ctx["available_at"] <= now_kyiv
                            or _lesson_date_is_closed(l, ctx["lesson_date"])
                            or _blocking_report_run(db, l, ctx["lesson_date"])
                            or (l.id, ctx["lesson_date"].isoformat()) in manual_dates):
                        continue
                    cand_start = ctx["start_dt"]
                    cand_report_time = ctx["available_at"]
                    cand_code = slot.lesson_code or cand_code
                    cand_title = slot.lesson_title or cand_title
                    break
                if not cand_start:
                    continue
            else:
                schedule = _lesson_schedule_context(l, p_settings, include_report_delay=True)
                if not schedule:
                    continue
                cand_start = schedule["start_dt"]
                cand_report_time = schedule["available_at"]
                if schedule["is_postponed"]:
                    if (_lesson_date_is_closed(l, schedule["lesson_date"])
                            or _blocking_report_run(db, l, schedule["lesson_date"])
                            or (l.id, schedule["lesson_date"].isoformat()) in manual_dates):
                        continue
                else:
                    while (cand_report_time <= now_kyiv or _lesson_date_is_closed(l, cand_start.date())
                           or (l.id, cand_start.date().isoformat()) in manual_dates):
                        cand_report_time += timedelta(days=7)
                        cand_start += timedelta(days=7)
            tg = _telegram_group_for_lesson(db, l)
            upcoming_reports.append({
                "lesson_id": l.id,
                "group_name": l.group_name or "",
                "telegram_group_name": tg.name if tg else "",
                "mapping_ready": bool(tg),
                "lesson_title": cand_title,
                "lesson_code": cand_code,
                "lesson_start": cand_start.isoformat(),
                "report_time": cand_report_time.isoformat(),
                "time_left": get_time_left_str(cand_report_time),
                "report_dt": cand_report_time,
            })
        if upcoming_reports:
            upcoming_reports.sort(key=lambda x: x["report_dt"])
            earliest = upcoming_reports[0]
            next_auto = {
                "lesson_id": earliest["lesson_id"],
                "group_name": earliest["group_name"],
                "telegram_group_name": earliest["telegram_group_name"],
                "mapping_ready": earliest["mapping_ready"],
                "lesson_title": earliest["lesson_title"],
                "lesson_code": earliest["lesson_code"],
                "lesson_start": earliest["lesson_start"],
                "report_time": earliest["report_time"],
                "time_left": earliest["time_left"],
            }

    reports_info = {
        "auto_reports_enabled": auto_reports_on,
        "report_delay_minutes": delay_min,
        "pending_count": len(pending_items),
        "pending_reports": pending_items,
        "next_auto_report": next_auto,
    }

    today_lessons = _collect_today_lessons(db, p_settings)

    return {
        "is_connected": is_connected,
        "total_groups": total_groups,
        "today_scheduled_count": today_count,
        "upcoming_messages": result_upcoming,
        "logika_connected": logika_connected,
        "logika_standby": logika_standby,
        "logika_teacher_name": logika_teacher_name,
        "logika_login": logika_login,
        "reports_info": reports_info,
        "today_lessons": today_lessons,
    }
