"""Google account selection, calendar discovery and public state."""
import hashlib
import json

from fastapi import HTTPException

from task_models import PlannerCalendar, PlannerConnection, PlannerExternalLink, PlannerItem

ACTIVE_STATES = ('connected', 'reauth', 'error')
READABLE_EVENT_ROLES = ('owner', 'writer', 'writerWithoutPrivateAccess', 'reader')


def active_connections(db):
    return db.query(PlannerConnection).filter(PlannerConnection.state.in_(ACTIVE_STATES)).order_by(
        PlannerConnection.state != 'connected', PlannerConnection.id).all()


def active_connection(db, connection_id=None):
    if connection_id:
        connection = db.get(PlannerConnection, connection_id)
        if not connection or connection.state not in ACTIVE_STATES:
            raise HTTPException(404, 'Підключений Google-акаунт не знайдено')
        return connection
    connections = active_connections(db)
    if not connections:
        raise HTTPException(409, 'Спочатку підключіть Google')
    return connections[0]


def public_connection(connection):
    return {'id': connection.id, 'email': connection.email, 'state': connection.state,
        'last_sync_at': connection.last_sync_at, 'next_sync_at': connection.next_sync_at,
        'sync_attempts': connection.sync_attempts, 'error': connection.last_error,
        'events_write': bool(connection.events_write)}


def combined_sync_result(results):
    if not results:
        return {'state': 'disconnected', 'connections': []}
    if len(results) == 1:
        return {**results[0], 'connections': results}
    states = {result['state'] for result in results}
    failures = [result for result in results if result['state'] in {'error', 'reauth'}]
    if not failures:
        state = 'connected' if 'connected' in states else 'waiting'
    elif len(failures) < len(results):
        state = 'partial'
    else:
        state = 'reauth' if states == {'reauth'} else 'error'
    response = {'state': state, 'connections': results}
    if failures:
        response['error'] = 'Не всі Google-акаунти синхронізовано. Перевірте стан підключень'
    return response


def can_read_events(role):
    return role in READABLE_EVENT_ROLES


def update_calendar_access(db, calendar, role, events_write):
    was_writable = bool(calendar.managed or calendar.writable)
    if calendar.managed and role != 'owner':
        calendar.managed = 0
    changed = calendar.access_role != role
    calendar.access_role = role
    if not can_read_events(role):
        calendar.visible = 0
    calendar.writable = int(bool(calendar.managed or (events_write and role in {'owner', 'writer'})))
    if changed or was_writable != bool(calendar.writable):
        calendar.sync_token = None
    for link, item in db.query(PlannerExternalLink, PlannerItem).join(
        PlannerItem, PlannerItem.id == PlannerExternalLink.item_id
    ).filter(PlannerExternalLink.calendar_id == calendar.id).all():
        if item.source != 'google' or item.deleted_at:
            continue
        recurring_instance = bool(json.loads(link.snapshot or '{}').get('recurringEventId'))
        item.read_only = int(not calendar.writable or recurring_instance)
        item.google_enabled = int(bool(calendar.managed or calendar.writable))
        item.google_calendar_id = calendar.id


def reconcile_reminders(db):
    from services.planner.reminder_policy import reconcile_calendar_reminders
    db.flush()
    reconcile_calendar_reminders(db)


def calendar_marker(account_id):
    return 'School Manager planner ' + hashlib.sha256(account_id.encode()).hexdigest()[:24]


async def refresh_calendar_list(db, connection, api):
    values, _ = await api.pages('/users/me/calendarList', {'maxResults': 250, 'showHidden': 'true'})
    restored = []
    seen = set()
    for value in values:
        seen.add(value['id'])
        existing = db.query(PlannerCalendar).filter_by(connection_id=connection.id, remote_id=value['id']).first()
        if existing:
            existing.name = value.get('summary', 'Календар')
        else:
            existing = PlannerCalendar(connection_id=connection.id, remote_id=value['id'], name=value.get('summary', 'Календар'),
                visible=int(can_read_events(value.get('accessRole'))))
            db.add(existing)
            db.flush()
        if (value.get('description') == calendar_marker(connection.account_id)
                and value.get('accessRole') == 'owner' and not existing.managed):
            existing.managed, existing.visible = 1, 1
            restored.append(existing.id)
            connection.next_sync_at = None
        update_calendar_access(db, existing, value.get('accessRole', 'reader'), connection.events_write)
        existing.color = value.get('backgroundColor')
    for calendar in db.query(PlannerCalendar).filter_by(connection_id=connection.id):
        if calendar.remote_id not in seen:
            calendar.visible = 0
            update_calendar_access(db, calendar, 'none', False)
    reconcile_reminders(db)
    db.commit()
    if restored:
        from logger import log_event
        for calendar_id in restored:
            log_event('INFO', 'Planner', f'Відновлено прив’язку наявного календаря School Manager, ID {calendar_id}')
