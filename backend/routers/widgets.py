"""Local widget data; no external synchronization or changes to reports."""
from datetime import datetime, timedelta
from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session
from database import get_db
from models import ParentReportLesson, ParentReportSettings
from routers.parents_report import (
    KYIV_TZ,
    _collect_pending,
    _lesson_schedule_context,
    _logika_slots_for_lesson,
    _parse_iso_datetime,
)
from services.planner.routes import PlannerRoute

router = APIRouter(prefix='/widgets', tags=['Віджети'], route_class=PlannerRoute)


@router.get('/lessons')
def upcoming_lessons(db: Session = Depends(get_db)):
    now = datetime.now(KYIV_TZ)
    settings = db.query(ParentReportSettings).first() or ParentReportSettings(default_duration_minutes=90)
    result = []
    for lesson in db.query(ParentReportLesson).filter(ParentReportLesson.is_paused == 0).all():
        slots = _logika_slots_for_lesson(db, lesson)
        if slots:
            # Показуємо реальні майбутні/поточні заняття групи з Logika (включно з 2+ на тиждень)
            for slot in slots:
                start = _parse_iso_datetime(slot.start_at)
                if not start:
                    continue
                end = _parse_iso_datetime(slot.end_at) or (start + timedelta(minutes=slot.duration_minutes or 90))
                if end <= now:
                    continue
                result.append({
                    'id': lesson.id,
                    'title': lesson.group_name,
                    'start': start.isoformat(),
                    'end': end.isoformat(),
                    'lesson_code': slot.lesson_code or lesson.lesson_code,
                    'lesson_title': slot.lesson_title or lesson.lesson_title,
                    'postponed': False,
                })
            continue
        schedule = _lesson_schedule_context(lesson, settings)
        if not schedule:
            continue
        start, end = schedule['start_dt'], schedule['end_dt']
        if schedule['is_postponed']:
            if end <= now:
                continue
        elif end <= now:
            start += timedelta(days=7); end += timedelta(days=7)
        result.append({'id': lesson.id, 'title': lesson.group_name, 'start': start.isoformat(), 'end': end.isoformat(),
                       'lesson_code': lesson.lesson_code, 'lesson_title': lesson.lesson_title, 'postponed': schedule['is_postponed']})
    return {'items': sorted(result, key=lambda item: item['start'])[:30]}


@router.get('/reports')
def pending_reports(db: Session = Depends(get_db)):
    settings = db.query(ParentReportSettings).first() or ParentReportSettings()
    # Match the review queue without persisting any inferred Telegram mappings.
    with db.no_autoflush:
        pending = _collect_pending(db, settings)
    return {
        'count': len(pending),
        'auto_enabled': bool(settings.auto_reports_enabled),
        'items': [{
            'id': item['id'],
            'title': item['group_name'],
            'date': item['lesson_run_date'],
            'end_time': item['end_time'],
            'delivery_status': item['delivery_status'],
            'manual_required': item['manual_required'],
            'mapping_ready': item['mapping_ready'],
        } for item in pending[:20]],
    }
