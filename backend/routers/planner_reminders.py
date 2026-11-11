from datetime import time
import json

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session

from database import get_db
from task_models import PlannerCalendar, PlannerReminderSetting
from services.planner.reminder_policy import DEFAULTS, decoded, reconcile_calendar_reminders
from services.planner.routes import PlannerRoute

router = APIRouter(prefix='/planner/reminder-settings', tags=['Нагадування'], route_class=PlannerRoute)


class ReminderPreferences(BaseModel):
    system: bool = True
    telegram: bool = False
    minutes_before: int = Field(default=0, ge=0, le=10080)


class CalendarReminderPreferences(ReminderPreferences):
    all_day_time: str = Field(default='09:00', pattern=r'^\d{2}:\d{2}$')

    @field_validator('all_day_time')
    @classmethod
    def valid_clock(cls, value):
        time.fromisoformat(value)
        return value


class CalendarReminderSetting(BaseModel):
    calendar_id: int = Field(ge=1)
    preferences: CalendarReminderPreferences | None = None


class ReminderSettingsRequest(BaseModel):
    defaults: CalendarReminderPreferences | None = None
    calendars: list[CalendarReminderSetting] = Field(default_factory=list, max_length=500)

    @field_validator('calendars')
    @classmethod
    def unique_calendars(cls, calendars):
        if len({calendar.calendar_id for calendar in calendars}) != len(calendars):
            raise ValueError('Налаштування календаря можна передати лише раз')
        return calendars


@router.get('')
def get_reminder_settings(db: Session = Depends(get_db)):
    stored = {row.scope: decoded(row.preferences, {}) for row in db.query(PlannerReminderSetting)}
    return {'defaults': {**DEFAULTS, **stored.get('global', {})}, 'calendars': [
        {'calendar_id': calendar.id, 'preferences': stored.get(f'calendar:{calendar.id}'),
         'effective': {**DEFAULTS, **stored.get('global', {}), **stored.get(f'calendar:{calendar.id}', {})}}
        for calendar in db.query(PlannerCalendar).order_by(PlannerCalendar.id)]}


@router.put('')
def update_reminder_settings(payload: ReminderSettingsRequest, db: Session = Depends(get_db)):
    changes = [('global', payload.defaults)] if payload.defaults is not None else []
    for calendar in payload.calendars:
        if not db.get(PlannerCalendar, calendar.calendar_id):
            raise HTTPException(404, 'Календар не знайдено')
        changes.append((f'calendar:{calendar.calendar_id}', calendar.preferences))
    for scope, preferences in changes:
        row = db.get(PlannerReminderSetting, scope)
        if preferences is None:
            if row:
                db.delete(row)
        elif row:
            row.preferences = json.dumps(preferences.model_dump())
        else:
            db.add(PlannerReminderSetting(scope=scope, preferences=json.dumps(preferences.model_dump())))
    db.flush()
    reconcile_calendar_reminders(db)
    db.commit()
    return get_reminder_settings(db)
