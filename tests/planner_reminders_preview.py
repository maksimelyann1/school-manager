"""Isolated browser fixture: no user DB, scheduler, OAuth or Telegram calls."""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from planner_preview import app, sessions
from routers import planner_reminders
from task_models import PlannerCalendar, PlannerConnection, PlannerExternalLink, PlannerItem
from services.planner.items import utc_now

frontend_route = app.router.routes.pop()
app.router.routes[:] = [route for route in app.router.routes if getattr(route, 'path', '') != '/api/planner/google/status']
app.include_router(planner_reminders.router, prefix='/api')

with sessions() as db:
    for identity, email in [('preview-one', 'teacher@example.test'), ('preview-two', 'second@example.test')]:
        db.add(PlannerConnection(id=identity, account_id=identity, email=email, state='connected', events_write=1))
    db.add_all([
        PlannerCalendar(id=1, connection_id='preview-one', remote_id='preview-personal', name='Мій календар', managed=1, visible=1, writable=1, access_role='owner'),
        PlannerCalendar(id=2, connection_id='preview-two', remote_id='preview-shared', name='Спільний · лише перегляд', managed=0, visible=1, writable=0, access_role='reader'),
    ])
    db.flush()
    day = (datetime.now(ZoneInfo('Europe/Kyiv')).date() + timedelta(days=1)).isoformat()
    db.add(PlannerItem(id='preview-readonly', title='ТЕСТ · Спільна подія', kind='event', category='event', status='open',
        source='google', read_only=1, google_connection_id='preview-two', google_calendar_id=2,
        start_date=day, end_date=day, start_at=f'{day}T09:00:00+00:00', end_at=f'{day}T10:00:00+00:00', timezone='Europe/Kyiv',
        created_at=utc_now(), updated_at=utc_now()))
    db.add(PlannerExternalLink(item_id='preview-readonly', calendar_id=2, event_id='preview-shared-event'))
    db.commit()

@app.get('/api/planner/google/status')
def status():
    accounts = [{'id': 'preview-one', 'email': 'teacher@example.test', 'state': 'connected', 'events_write': True},
                {'id': 'preview-two', 'email': 'second@example.test', 'state': 'connected', 'events_write': False}]
    return {'configured': True, 'connection': accounts[0], 'connections': accounts, 'calendars': [
        {'id': 1, 'name': 'Мій календар', 'connection_id': 'preview-one', 'account_email': accounts[0]['email'], 'connection_state': 'connected', 'managed': True, 'visible': True, 'writable': True},
        {'id': 2, 'name': 'Спільний · лише перегляд', 'connection_id': 'preview-two', 'account_email': accounts[1]['email'], 'connection_state': 'connected', 'managed': False, 'visible': True, 'writable': False},
    ]}

app.router.routes.append(frontend_route)

if __name__ == '__main__':
    import uvicorn
    uvicorn.run(app, host='127.0.0.1', port=8769)
