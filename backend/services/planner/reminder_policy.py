"""Local reminder defaults and occurrence reconciliation, independent of Google writes."""
from collections import defaultdict
from datetime import datetime, time, timedelta, timezone
import json
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import and_, or_

from task_models import (PlannerCalendar, PlannerConnection, PlannerExternalLink, PlannerItem,
                         PlannerReminder, PlannerReminderOverride, PlannerReminderSetting)
from services.planner.google_accounts import ACTIVE_STATES, can_read_events
from services.planner.items import utc_now, zone
from services.planner.recurrence import occurrence_key, recurrence_rule

DEFAULTS = {'system': True, 'telegram': False, 'minutes_before': 0, 'all_day_time': '09:00'}
TERMINAL = {'sent', 'missed', 'elapsed'}
ACTIVE = {'pending', 'scheduled', 'uncertain', 'cancel_pending', 'error'}


def decoded(value, fallback=None):
    try:
        return json.loads(value) if value else fallback
    except (TypeError, ValueError):
        return fallback


def effective_preferences(db, item, occurrence=None, settings=None, overrides=None):
    settings = settings if settings is not None else {
        row.scope: decoded(row.preferences, {}) for row in db.query(PlannerReminderSetting)}
    result = {**DEFAULTS, **settings.get('global', {})}
    if item.google_calendar_id:
        result.update(settings.get(f'calendar:{item.google_calendar_id}', {}))
    # Calendar Telegram settings only prefill the new-event form.
    result['telegram'] = False
    if item.kind != 'event':
        result.update(system=False, telegram=False)
    result.update(decoded(item.reminder_preferences, {}))
    if occurrence:
        overrides = overrides if overrides is not None else {
            row.occurrence_key: decoded(row.preferences, {}) for row in
            db.query(PlannerReminderOverride).filter_by(item_id=item.id)}
        result.update(overrides.get(occurrence, {}))
    return result


def telegram_opted_in(item_preferences, occurrence_preferences):
    item = decoded(item_preferences, {})
    occurrence = decoded(occurrence_preferences, {})
    return occurrence.get('telegram', item.get('telegram')) is True


def preferences_data(db, item, settings=None, overrides=None):
    value = effective_preferences(db, item, settings=settings)
    override_rows = overrides
    if override_rows is None:
        override_rows = (db.query(PlannerReminderOverride).filter_by(item_id=item.id).all()
                         if item.recurrence and item.recurrence != '[]' else [])
    return {'reminder_preferences': {key: value[key] for key in ('system', 'telegram', 'minutes_before')},
            'reminder_preferences_inherited': not bool(item.reminder_preferences),
            'reminder_preferences_override': decoded(item.reminder_preferences),
            'reminder_all_day_time': value['all_day_time'],
            'reminder_occurrence_preferences': {row.occurrence_key: decoded(row.preferences, {}) for row in override_rows}}


def cancel_generated(reminder):
    if reminder.state in TERMINAL or reminder.state in {'cancelled', 'cancel_pending'}:
        return
    reminder.state = 'cancel_pending' if reminder.channel == 'telegram' and (
        reminder.scheduled_message_id or reminder.random_id) else 'cancelled'
    reminder.next_attempt_at = None
    reminder.updated_at = utc_now()


def revoke_inherited_telegram_reminders(db):
    """Queue cancellation of v2.16 alerts made without an event opt-in."""
    rows = db.query(PlannerReminder, PlannerItem.reminder_preferences, PlannerReminderOverride.preferences).outerjoin(
        PlannerItem, PlannerItem.id == PlannerReminder.item_id).outerjoin(
        PlannerReminderOverride, and_(PlannerReminderOverride.item_id == PlannerReminder.item_id,
                                     PlannerReminderOverride.occurrence_key == PlannerReminder.occurrence_key)
    ).filter(PlannerReminder.channel == 'telegram', PlannerReminder.generated == 1,
             PlannerReminder.state.in_(ACTIVE - {'cancel_pending'}))
    for reminder, item_preferences, occurrence_preferences in rows:
        if not telegram_opted_in(item_preferences, occurrence_preferences):
            cancel_generated(reminder)


def reconciliation_context(db):
    links = db.query(PlannerExternalLink.calendar_id, PlannerExternalLink.event_id,
                     PlannerExternalLink.item_id, PlannerExternalLink.snapshot).all()
    linked = {(row.calendar_id, row.event_id): row.item_id for row in links}
    exceptions, parents = {}, {}
    for row in links:
        event = decoded(row.snapshot, {})
        parent = linked.get((row.calendar_id, event.get('recurringEventId')))
        original = event.get('originalStartTime', {})
        original_start = original.get('dateTime') or original.get('date')
        if parent:
            parents[row.item_id] = parent
            if original_start:
                try:
                    exceptions.setdefault(parent, set()).add(occurrence_key(original_start))
                except (ValueError, TypeError):
                    continue
    calendars = {row.id: row for row in db.query(PlannerCalendar)}
    connections = {row.id: row for row in db.query(PlannerConnection)}
    settings = {row.scope: decoded(row.preferences, {}) for row in db.query(PlannerReminderSetting)}
    shared = defaultdict(list)
    for link in links:
        calendar = calendars.get(link.calendar_id)
        connection = connections.get(calendar.connection_id) if calendar else None
        if calendar and (calendar.managed or can_read_events(calendar.access_role)) and connection and connection.state in ACTIVE_STATES:
            shared[calendar.remote_id, link.event_id].append((link.item_id, calendar))
    shared_copies = [copies for copies in shared.values() if len(copies) > 1]
    item_ids = list(set(parents.values()) | {item_id for copies in shared_copies for item_id, _ in copies})
    related_items = {}
    for start in range(0, len(item_ids), 500):
        ids = item_ids[start:start + 500]
        related_items.update({item.id: item for item in db.query(PlannerItem).filter(PlannerItem.id.in_(ids))})
    duplicates = set()
    for copies in shared_copies:
        active = [(related_items[item_id], calendar) for item_id, calendar in copies
                  if item_id in related_items and not related_items[item_id].deleted_at and related_items[item_id].status == 'open']
        def priority(pair):
            item, calendar = pair
            preferences = effective_preferences(db, item, settings=settings)
            return (not bool(item.reminder_preferences), not (preferences['system'] or preferences['telegram']),
                    not bool(calendar.writable or calendar.managed), calendar.id, item.id)
        active.sort(key=priority)
        duplicates.update(item.id for item, _ in active[1:])
    return {'settings': settings,
            'calendars': calendars, 'connections': connections,
            'exceptions': exceptions, 'parents': parents, 'related_items': related_items, 'duplicates': duplicates}


def eligible(item, context):
    if item.deleted_at or item.status != 'open' or not item.start_date or item.id in context['duplicates']:
        return False
    if item.kind != 'event' and not item.reminder_preferences:
        return False
    if item.google_calendar_id:
        calendar = context['calendars'].get(item.google_calendar_id)
        connection = context['connections'].get(calendar.connection_id) if calendar else None
        if not calendar or not (calendar.managed or can_read_events(calendar.access_role)) or not connection or connection.state not in ACTIVE_STATES:
            return False
    parent_id = context['parents'].get(item.id)
    if parent_id:
        parent = context['related_items'].get(parent_id)
        if parent and (parent.deleted_at or parent.status != 'open' or not decoded(parent.recurrence, [])):
            return False
    return True


def occurrence_starts(item, now, context, preferences):
    local_zone = zone(item.timezone)
    start = (datetime.fromisoformat(item.start_at).astimezone(local_zone) if item.start_at
             else datetime.combine(datetime.fromisoformat(item.start_date).date(), time()))
    lines = decoded(item.recurrence, [])
    if not lines:
        return [('single', start)]
    # Rolling horizon bounds storage for endless series; a scheduler tick extends it.
    lower = (now - timedelta(minutes=5)).astimezone(local_zone)
    upper = (now + timedelta(days=32, minutes=preferences['minutes_before'])).astimezone(local_zone)
    if not item.start_at:
        lower, upper = lower.replace(tzinfo=None), upper.replace(tzinfo=None)
    values = []
    for occurrence in recurrence_rule(lines, start).xafter(lower - timedelta(days=1), inc=True):
        if occurrence > upper or len(values) >= 512:
            break
        if item.start_at and occurrence == start:
            occurrence = start
        if item.start_at and occurrence.astimezone(timezone.utc).astimezone(local_zone).replace(tzinfo=None) != occurrence.replace(tzinfo=None):
            continue
        key = occurrence_key(occurrence.isoformat()) if item.start_at else occurrence.date().isoformat()
        if key not in context['exceptions'].get(item.id, set()):
            values.append((key, occurrence))
    return values


def _reconcile_item(db, item, now, context, rows, overrides):
    generated = {(row.channel, row.occurrence_key or 'single'): row for row in rows if row.generated}
    occupied = {(row.channel, row.remind_at): row for row in rows}
    desired = set()
    active = eligible(item, context)
    if active:
        defaults = effective_preferences(db, item, settings=context['settings'])
        for key, start in occurrence_starts(item, now, context, defaults):
            preferences = effective_preferences(db, item, key, context['settings'], overrides)
            event_start = start if item.start_at else datetime.combine(start.date(), time.fromisoformat(preferences['all_day_time']), tzinfo=zone(item.timezone))
            event_start = event_start.astimezone(timezone.utc)
            target = event_start - timedelta(minutes=preferences['minutes_before'])
            for channel in ('system', 'telegram'):
                if not preferences[channel] or target < now - timedelta(minutes=5):
                    continue
                identity = (channel, key)
                desired.add(identity)
                reminder = generated.get(identity)
                stamp = target.isoformat()
                collision = occupied.get((channel, stamp))
                if collision and collision is not reminder:
                    # Keep a legacy manually-created reminder at the same instant unique.
                    if collision.state not in {'cancelled', 'missed', 'elapsed'}:
                        continue
                    if reminder is None and not collision.generated:
                        reminder = collision
                        reminder.generated, reminder.occurrence_key = 1, key
                    else:
                        db.delete(collision)
                        db.flush([collision])
                        generated.pop((channel, collision.occurrence_key or 'single'), None)
                        occupied.pop((channel, stamp), None)
                if reminder is None:
                    reminder = PlannerReminder(id=uuid5(NAMESPACE_URL, f'school-manager:{item.id}:{channel}:{key}').hex,
                        item_id=item.id, channel=channel, remind_at=stamp, generated=1,
                        occurrence_key=key, occurrence_start=event_start.isoformat(), revision=item.revision,
                        updated_at=utc_now())
                    db.add(reminder)
                    occupied[channel, stamp] = reminder
                elif reminder.state != 'cancel_pending':
                    changed = reminder.remind_at != target.isoformat() or reminder.revision != item.revision
                    rearm = reminder.remind_at != target.isoformat() and target > now
                    if (changed or reminder.state == 'cancelled') and (reminder.state not in TERMINAL or rearm):
                        if reminder.state == 'cancelled' or reminder.state in TERMINAL:
                            reminder.random_id, reminder.scheduled_message_id = None, None
                        occupied.pop((channel, reminder.remind_at), None)
                        reminder.remind_at, reminder.occurrence_start = stamp, event_start.isoformat()
                        occupied[channel, stamp] = reminder
                        reminder.revision = item.revision
                        reminder.state = 'uncertain' if reminder.state == 'uncertain' else 'pending'
                        reminder.error, reminder.next_attempt_at, reminder.attempts = None, None, 0
                        reminder.updated_at = utc_now()
    for identity, reminder in generated.items():
        if identity not in desired:
            # Keep overdue, unchanged alerts for the delivery worker to mark as missed.
            if (active and reminder.revision == item.revision and reminder.remind_at < (now - timedelta(minutes=5)).isoformat()
                    and identity[1] not in context['exceptions'].get(item.id, set())
                    and effective_preferences(db, item, identity[1], context['settings'], overrides)[reminder.channel]):
                continue
            cancel_generated(reminder)


def reconcile_item_reminders(db, item, now=None):
    """Reconcile within the caller's transaction; never sends or commits."""
    db.flush()
    context = reconciliation_context(db)
    rows = db.query(PlannerReminder).filter_by(item_id=item.id).all()
    overrides = {row.occurrence_key: decoded(row.preferences, {}) for row in
                 db.query(PlannerReminderOverride).filter_by(item_id=item.id)} if item.recurrence != '[]' else {}
    _reconcile_item(db, item, now or datetime.now(timezone.utc), context, rows, overrides)
    db.flush()


def reconcile_calendar_reminders(db, now=None):
    db.flush()
    context = reconciliation_context(db)
    now = now or datetime.now(timezone.utc)
    recent = (now - timedelta(days=2)).date().isoformat()
    active_items = db.query(PlannerReminder.item_id).filter(PlannerReminder.generated == 1, PlannerReminder.state.in_(ACTIVE))
    candidates = or_(PlannerItem.id.in_(active_items), and_(
        PlannerItem.status == 'open', PlannerItem.deleted_at.is_(None),
        or_(PlannerItem.kind == 'event', PlannerItem.reminder_preferences.isnot(None)),
        or_(PlannerItem.start_date >= recent, PlannerItem.recurrence != '[]')))
    items = db.query(PlannerItem).filter(candidates).all()
    if not items:
        return
    ids = db.query(PlannerItem.id).filter(candidates)
    reminders, overrides = defaultdict(list), defaultdict(dict)
    for row in db.query(PlannerReminder).filter(PlannerReminder.item_id.in_(ids)):
        reminders[row.item_id].append(row)
    for row in db.query(PlannerReminderOverride).filter(PlannerReminderOverride.item_id.in_(ids)):
        overrides[row.item_id][row.occurrence_key] = decoded(row.preferences, {})
    for item in items:
        _reconcile_item(db, item, now, context, reminders[item.id], overrides[item.id])
    db.flush()
