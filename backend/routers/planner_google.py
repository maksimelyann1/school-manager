import asyncio
from uuid import uuid4
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session
from database import get_db, SessionLocal
from task_models import PlannerCalendar, PlannerConnection
from services.planner.google_auth import oauth, client_config, config_path, access_token, delete_token, load_token, EVENTS_SCOPE
from services.planner.google_sync import GoogleAPI, sync_google, sync_lock
from services.planner.google_accounts import (active_connection, active_connections, public_connection, combined_sync_result,
    calendar_marker, can_read_events, update_calendar_access, refresh_calendar_list, reconcile_reminders)

from services.planner.routes import PlannerRoute
router = APIRouter(prefix='/planner/google', tags=['Google Календар'], route_class=PlannerRoute)


@router.get('/status')
def status(db: Session = Depends(get_db)):
    try:
        client_config()
        configured = True
    except HTTPException:
        configured = False
    connections = active_connections(db)
    by_id = {connection.id: connection for connection in connections}
    calendars = db.query(PlannerCalendar).filter(PlannerCalendar.connection_id.in_(by_id)).order_by(PlannerCalendar.id).all() if by_id else []
    return {'configured': configured, 'config_path': str(config_path()), 'oauth_state': oauth.state, 'oauth_error': oauth.error,
        'oauth_notice': getattr(oauth, 'notice', None),
        'connection': public_connection(connections[0]) if connections else None,
        'connections': [public_connection(connection) for connection in connections],
        'calendars': [{'id': c.id, 'name': c.name, 'managed': bool(c.managed), 'visible': bool(c.visible),
            'writable': bool(c.writable or c.managed), 'access_role': c.access_role,
            'connection_id': c.connection_id, 'account_email': by_id[c.connection_id].email,
            'connection_state': by_id[c.connection_id].state} for c in calendars]}


async def connected(person):
    async with sync_lock:
        with SessionLocal() as db:
            token = await asyncio.to_thread(load_token, person['sub'])
            current = db.query(PlannerConnection).filter_by(account_id=person['sub']).first()
            if current is None:
                current = PlannerConnection(id=uuid4().hex, account_id=person['sub'])
                db.add(current)
            current.email, current.state, current.last_error, current.next_sync_at = person.get('email', ''), 'connected', None, None
            current.sync_attempts = 0
            current.events_write = int(EVENTS_SCOPE in (token or {}).get('scope', '').split())
            db.flush()
            for calendar in db.query(PlannerCalendar).filter_by(connection_id=current.id):
                role = 'owner' if calendar.managed else calendar.access_role
                update_calendar_access(db, calendar, role, current.events_write)
            reconcile_reminders(db)
            db.commit()


@router.post('/connect')
async def connect():
    return await oauth.start(connected)


@router.post('/cancel')
async def cancel_login():
    await oauth.stop()
    return {'ok': True}


@router.post('/disconnect')
async def disconnect(connection_id: str | None = None, db: Session = Depends(get_db)):
    await oauth.stop()
    async with sync_lock:
        connection = active_connection(db, connection_id)
        await asyncio.to_thread(delete_token, connection.account_id)
        connection.state = 'disconnected'
        reconcile_reminders(db)
        db.commit()
        oauth.state = 'idle'
    return {'ok': True}


@router.post('/calendars')
async def discover_calendars(db: Session = Depends(get_db), connection_id: str | None = None):
    async with sync_lock:
        connections = [active_connection(db, connection_id)] if connection_id else active_connections(db)
        if not connections:
            active_connection(db)
        errors = []
        for connection in connections:
            try:
                await discover_connection_calendars(db, connection)
            except Exception as error:
                db.rollback()
                from services.planner.google_errors import safe_google_error
                from logger import log_event
                log_event('ERROR', 'Planner', f'Не вдалося оновити список Google календарів; {safe_google_error(error)}')
                if len(connections) == 1:
                    raise
                errors.append({'connection_id': connection.id, 'error': 'Не вдалося оновити список календарів цього акаунта'})
        result = status(db)
        if errors:
            result.update(discovery_errors=errors, error='Не всі списки Google календарів оновлено')
        return result


async def discover_connection_calendars(db, connection):
    api = GoogleAPI(await access_token(connection.account_id))
    try:
        await refresh_calendar_list(db, connection, api)
    finally:
        await api.close()


@router.post('/calendar')
async def create_calendar(connection_id: str | None = None, db: Session = Depends(get_db)):
    async with sync_lock:
        connection = active_connection(db, connection_id)
        existing = db.query(PlannerCalendar).filter_by(connection_id=connection.id, managed=1).first()
        if existing:
            return status(db)
        api = GoogleAPI(await access_token(connection.account_id))
        marker = calendar_marker(connection.account_id)
        try:
            calendars, _ = await api.pages('/users/me/calendarList', {'maxResults': 250, 'showHidden': 'true'})
            value = next((c for c in calendars if c.get('description') == marker and c.get('accessRole') == 'owner'), None)
            if value is None:
                value = await api.request('POST', '/calendars', json={'summary': 'School Manager', 'description': marker, 'timeZone': 'Europe/Kyiv'})
            record = db.query(PlannerCalendar).filter_by(connection_id=connection.id, remote_id=value['id']).first()
            if record is None:
                record = PlannerCalendar(connection_id=connection.id, remote_id=value['id'], name='School Manager')
                db.add(record)
                db.flush()
            record.managed, record.visible = 1, 1
            update_calendar_access(db, record, 'owner', connection.events_write)
            connection.next_sync_at = None
            reconcile_reminders(db)
            db.commit()
        finally:
            await api.close()
    return status(db)


class CalendarChoice(BaseModel):
    visible: bool


@router.patch('/calendars/{calendar_id}')
async def select_calendar(calendar_id: int, payload: CalendarChoice, db: Session = Depends(get_db)):
    async with sync_lock:
        calendar = db.get(PlannerCalendar, calendar_id)
        if not calendar:
            raise HTTPException(404, 'Календар не знайдено')
        connection = active_connection(db, calendar.connection_id)
        if payload.visible and not can_read_events(calendar.access_role):
            raise HTTPException(409, 'Цей Google-календар не надає доступу до подій. Оновіть список календарів')
        calendar.visible = 1 if calendar.managed else int(payload.visible)
        if calendar.visible:
            calendar.sync_token = None
        connection.next_sync_at = None
        reconcile_reminders(db)
        db.commit()
    return status(db)


@router.post('/sync')
async def manual_sync(connection_id: str | None = None, db: Session = Depends(get_db)):
    discovery = await discover_calendars(db, connection_id)
    errors = discovery.get('discovery_errors', [])
    if not errors:
        return await sync_google(force=True, connection_id=connection_id) if connection_id else await sync_google(force=True)
    failed_ids = {error['connection_id'] for error in errors}
    results = [{'state': 'error', **error} for error in errors]
    for connection in discovery['connections']:
        if connection['id'] not in failed_ids:
            result = await sync_google(force=True, connection_id=connection['id'])
            results.append({**result, 'connection_id': connection['id']})
    return combined_sync_result(results)
