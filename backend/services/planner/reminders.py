import asyncio
from datetime import datetime, timedelta, timezone
import json
import secrets
from sqlalchemy import and_, case, or_

from pyrogram import raw
from pyrogram.errors import FloodWait, MessageNotModified, RPCError, ScheduleDateTooLate, ScheduleTooMuch

from database import SessionLocal
from logger import log_event
from pyrogram_client import pyrogram_manager
from system_notifications import show_system_notification
from task_models import PlannerItem, PlannerReminder, PlannerReminderOverride, PlannerReminderSetting
from telegram_send_queue import telegram_send_queue
from services.planner.items import utc_now, serialize, zone
from services.planner.reminder_policy import decoded, revoke_inherited_telegram_reminders, telegram_opted_in

reminder_lock = asyncio.Lock()
telegram_reminder_lock = asyncio.Lock()
TELEGRAM_COOLDOWN_SCOPE = 'runtime:telegram_reminders'
TELEGRAM_COOLDOWN_MESSAGE = 'Telegram тимчасово обмежив запити. Повторимо після паузи'


def reminder_text(item, reminder):
    value = serialize(item)
    if reminder.occurrence_start:
        start = datetime.fromisoformat(reminder.occurrence_start).astimezone(zone(item.timezone))
        value['date'], value['time'] = start.date().isoformat(), start.strftime('%H:%M') if item.start_at else None
    details = ' '.join(part for part in (value['date'], value['time']) if part)
    return f'🔔 {item.title}\n{details}'


def scheduled_timestamp(message):
    scheduled = getattr(message, 'date', None)
    return int(scheduled.timestamp()) if isinstance(scheduled, datetime) else scheduled


def match_scheduled_message(db, reminder, history, *, allow_text_match=True):
    """Accept a known ID, a legacy marker, or one unclaimed exact request match."""
    if reminder.scheduled_message_id:
        return next((message for message in history if message.id == reminder.scheduled_message_id), None)
    legacy = [message for message in history if f'Нагадування №{reminder.id[:12]}' in (getattr(message, 'message', '') or '')]
    if len(legacy) == 1:
        return legacy[0]
    if not allow_text_match or not reminder.message_text or not reminder.message_schedule_at:
        return None
    claimed = {row.scheduled_message_id for row in db.query(PlannerReminder).filter(
        PlannerReminder.id != reminder.id, PlannerReminder.account_id == reminder.account_id,
        PlannerReminder.scheduled_message_id.isnot(None))}
    target = int(datetime.fromisoformat(reminder.message_schedule_at).timestamp())
    matches = []
    for message in history:
        if (message.id not in claimed and getattr(message, 'message', None) == reminder.message_text
                and scheduled_timestamp(message) == target):
            matches.append(message)
    return matches[0] if len(matches) == 1 else None


async def scheduled_history(client, peer):
    response = await client.invoke(raw.functions.messages.GetScheduledHistory(peer=peer, hash=0), retries=0, timeout=20, sleep_threshold=0)
    return getattr(response, 'messages', [])


async def process_telegram(db, item, reminder, now):
    if not pyrogram_manager.is_connected or not pyrogram_manager.client:
        return
    client = pyrogram_manager.client
    me = getattr(client, 'me', None) or await client.get_me()
    if reminder.account_id and reminder.account_id != str(me.id):
        reminder.error = 'Нагадування належить іншому Telegram-акаунту. Підключіть його для зміни'
        reminder.next_attempt_at = (now + timedelta(minutes=5)).isoformat()
        db.commit()
        return
    inherited_cancellation = False
    if reminder.state == 'cancel_pending' and reminder.generated:
        occurrence = db.query(PlannerReminderOverride.preferences).filter_by(
            item_id=reminder.item_id, occurrence_key=reminder.occurrence_key).scalar()
        inherited_cancellation = not telegram_opted_in(item.reminder_preferences, occurrence)
        if inherited_cancellation and not reminder.account_id:
            reminder.error = 'Не вдалося визначити Telegram-акаунт нагадування. Перевірте «Збережене»'
            reminder.next_attempt_at = (now + timedelta(minutes=5)).isoformat()
            db.commit()
            return
    reminder.account_id = str(me.id)
    peer = raw.types.InputPeerSelf()
    target = datetime.fromisoformat(reminder.remind_at)
    text = reminder_text(item, reminder)
    if reminder.state in {'uncertain', 'cancel_pending'} or reminder.scheduled_message_id:
        history = await scheduled_history(client, peer)
        match = match_scheduled_message(db, reminder, history, allow_text_match=not inherited_cancellation)
        if match and inherited_cancellation and db.query(PlannerReminder.id).filter(
                PlannerReminder.id != reminder.id, PlannerReminder.account_id == reminder.account_id,
                PlannerReminder.scheduled_message_id == match.id, PlannerReminder.state != 'cancelled').first():
            reminder.error = 'Не вдалося однозначно визначити повідомлення. Перевірте «Збережене»'
            reminder.next_attempt_at = (now + timedelta(minutes=5)).isoformat()
            db.commit()
            return
        if match:
            reminder.scheduled_message_id = match.id
            if (reminder.state != 'cancel_pending' and target > now and getattr(match, 'message', None) == text
                    and scheduled_timestamp(match) == int(target.timestamp())):
                reminder.state, reminder.text_version = 'scheduled', 1
                reminder.error, reminder.next_attempt_at = None, None
                reminder.updated_at = utc_now()
                db.commit()
                return
        elif reminder.state == 'cancel_pending':
            submitted_at = datetime.fromisoformat(reminder.message_schedule_at) if reminder.message_schedule_at else target
            if not reminder.scheduled_message_id and reminder.random_id and submitted_at > now:
                reminder.error = 'Telegram не підтвердив скасування. Перевірте відкладені повідомлення у «Збереженому»'
                reminder.next_attempt_at = (now + timedelta(minutes=5)).isoformat()
            else:
                reminder.state = 'cancelled'
            reminder.updated_at = utc_now()
            db.commit()
            return
        elif target <= now:
            reminder.state, reminder.updated_at = 'elapsed', utc_now()
            db.commit()
            return
        elif reminder.state == 'uncertain' or reminder.scheduled_message_id:
            reminder.state = 'uncertain'
            reminder.error = 'Telegram не підтвердив стан. Перевірте відкладені повідомлення у «Збереженому»'
            reminder.next_attempt_at = (now + timedelta(minutes=5)).isoformat()
            db.commit()
            return
        if reminder.state == 'scheduled':
            return
    if target <= now and reminder.state != 'cancel_pending':
        reminder.state, reminder.updated_at = 'missed', utc_now()
        db.commit()
        return
    revision, desired_state = reminder.revision, reminder.state
    reminder.random_id = reminder.random_id or str(secrets.randbits(63) or 1)
    if desired_state == 'cancel_pending':
        request = raw.functions.messages.DeleteScheduledMessages(peer=peer, id=[reminder.scheduled_message_id])
    elif reminder.scheduled_message_id:
        request = raw.functions.messages.EditMessage(peer=peer, id=reminder.scheduled_message_id,
            message=text, schedule_date=int(target.timestamp()))
    else:
        request = raw.functions.messages.SendMessage(peer=peer, random_id=int(reminder.random_id),
            message=text, schedule_date=int(target.timestamp()))
    if desired_state != 'cancel_pending':
        reminder.state = 'uncertain'
        reminder.message_text, reminder.message_schedule_at, reminder.text_version = text, target.isoformat(), 1
    reminder.updated_at = utc_now()
    db.commit()

    async def send():
        db.refresh(reminder)
        db.refresh(item)
        if desired_state != 'cancel_pending' and (reminder.revision != revision or reminder.remind_at != target.isoformat()
                or reminder.state in {'cancelled', 'cancel_pending'} or item.deleted_at or item.status != 'open'):
            return {'ok': False, 'stale': True}
        if desired_state != 'cancel_pending' and target <= datetime.now(timezone.utc):
            return {'ok': False, 'expired': True}
        try:
            result = await client.invoke(request, retries=0, timeout=25, sleep_threshold=0)
            message_id = reminder.scheduled_message_id
            for event in getattr(result, 'updates', []):
                if isinstance(event, raw.types.UpdateNewScheduledMessage):
                    message_id = event.message.id
            return {'ok': True, 'message_id': message_id}
        except MessageNotModified:
            return {'ok': True, 'message_id': reminder.scheduled_message_id}
        except FloodWait as err:
            return {'ok': False, 'definite': True, 'temporary': True, 'flood_wait': max(1, err.value),
                    'description': TELEGRAM_COOLDOWN_MESSAGE}
        except ScheduleTooMuch:
            return {'ok': False, 'definite': True, 'temporary': True, 'delay': 900,
                    'description': 'Черга відкладених повідомлень Telegram заповнена. Повторимо пізніше'}
        except ScheduleDateTooLate:
            return {'ok': False, 'definite': True, 'temporary': True, 'delay': 86400,
                    'description': 'Telegram поки не приймає таку далеку дату. Повторимо пізніше'}
        except RPCError as err:
            return {'ok': False, 'definite': getattr(err, 'CODE', 500) < 500 and 'RANDOM_ID_DUPLICATE' not in str(err), 'description': f'Telegram відхилив нагадування ({type(err).__name__})'}
        except Exception:
            return {'ok': False, 'definite': False, 'description': 'Telegram не підтвердив планування. Перевіряємо відкладені повідомлення'}

    result = await telegram_send_queue.run(f'Нагадування {reminder.id[:12]}', send, retries=0, module='Planner')
    db.refresh(reminder)
    if result.get('stale'):
        if reminder.state not in {'cancelled', 'cancel_pending'}:
            reminder.state = 'pending'
        db.commit()
        return
    if result.get('expired'):
        if reminder.state != 'cancel_pending':
            reminder.state, reminder.updated_at = 'missed', utc_now()
        db.commit()
        return
    if result['ok']:
        reminder.scheduled_message_id = result.get('message_id')
        if desired_state == 'cancel_pending':
            reminder.state = 'cancelled'
        elif reminder.state != 'cancel_pending' and reminder.revision == revision:
            reminder.state = 'scheduled' if reminder.scheduled_message_id else 'uncertain'
        reminder.error = None
    else:
        if not result.get('temporary'):
            reminder.attempts += 1
        reminder.error = result['description']
        if reminder.state != 'cancel_pending' and result.get('definite'):
            reminder.state = 'error' if reminder.attempts >= 5 and not result.get('temporary') else 'pending'
        if 'flood_wait' in result:
            return result['flood_wait']  # The worker saves the reminder and cooldown together.
        reminder.next_attempt_at = (now + timedelta(seconds=result.get('delay', min(3600, 60 * 2 ** min(reminder.attempts, 5))))).isoformat()
    reminder.updated_at = utc_now()
    db.commit()


def defer_after_error(db, reminder_id, now, error):
    db.rollback()
    reminder = db.get(PlannerReminder, reminder_id)
    if not reminder:
        return
    message = f'Не вдалося обробити нагадування ({type(error).__name__})'
    if reminder.error != message:
        log_event('ERROR', 'Planner', f'{message}, ID {reminder.id}')
    reminder.error = message
    reminder.next_attempt_at = (now + timedelta(minutes=5)).isoformat()
    db.commit()


def ready_reminders(db, channel, now):
    return db.query(PlannerReminder).filter(
        PlannerReminder.channel == channel,
        or_(PlannerReminder.next_attempt_at.is_(None), PlannerReminder.next_attempt_at <= now.isoformat()),
    )


def telegram_cooldown_active(db, scopes, now):
    for scope in scopes:
        setting = db.get(PlannerReminderSetting, scope)
        until = decoded(setting.preferences, {}).get('until') if setting else None
        if isinstance(until, str) and until > now.isoformat():
            return True
    return False


def pause_telegram_reminders(db, scope, reminder, seconds):
    retry_at = (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat()
    setting = db.get(PlannerReminderSetting, scope)
    if setting is None:
        setting = PlannerReminderSetting(scope=scope)
        db.add(setting)
    setting.preferences = json.dumps({'until': retry_at})
    if reminder is not None:
        reminder.error = TELEGRAM_COOLDOWN_MESSAGE
        reminder.next_attempt_at = retry_at
        reminder.updated_at = utc_now()
    db.commit()
    log_event('WARNING', 'Planner', f'Telegram призупинив обробку нагадувань на {seconds} с')


async def process_system_reminders():
    if reminder_lock.locked():
        return
    async with reminder_lock:
        db = SessionLocal()
        try:
            now = datetime.now(timezone.utc)
            from services.planner.reminder_policy import reconcile_calendar_reminders
            reconcile_calendar_reminders(db, now)
            db.commit()
            rows = ready_reminders(db, 'system', now).filter(PlannerReminder.state == 'pending',
                PlannerReminder.remind_at <= now.isoformat()).order_by(PlannerReminder.remind_at).limit(200).with_entities(PlannerReminder.id).all()
            missed = 0
            for (reminder_id,) in rows:
                try:
                    reminder = db.get(PlannerReminder, reminder_id, populate_existing=True)
                    if not reminder or reminder.state != 'pending' or reminder.remind_at > now.isoformat():
                        continue
                    item = db.get(PlannerItem, reminder.item_id)
                    if not item:
                        continue
                    if item.deleted_at or item.status != 'open':
                        reminder.state = 'cancelled'
                    elif now - datetime.fromisoformat(reminder.remind_at) > timedelta(minutes=5):
                        reminder.state = 'missed'
                        missed += 1
                    else:
                        reminder.state = 'sent'
                        reminder.updated_at = utc_now()
                        db.commit()  # At-most-once local notification after process restart.
                        shown = await asyncio.to_thread(show_system_notification, 'Нагадування · School Manager',
                                                        item.title, target=f'/tasks?item_id={item.id}')
                        if not shown:
                            reminder.state, reminder.error = 'missed', 'Системні сповіщення вимкнені або недоступні'
                    reminder.updated_at = utc_now()
                    db.commit()
                except Exception as error:
                    defer_after_error(db, reminder_id, now, error)
            if missed:
                await asyncio.to_thread(show_system_notification, 'Пропущені нагадування',
                                        f'Поки застосунок був неактивний, минув час {missed} нагадувань. Перегляньте задачник.',
                                        target='/tasks?bucket=reminders')
            cutoff = (now - timedelta(days=30)).isoformat()
            db.query(PlannerReminder).filter(PlannerReminder.state.in_(['sent', 'cancelled', 'elapsed', 'missed']), PlannerReminder.updated_at < cutoff).delete(synchronize_session=False)
            db.commit()
        finally:
            db.close()


async def process_telegram_reminders():
    if telegram_reminder_lock.locked() or not pyrogram_manager.is_connected or not pyrogram_manager.client:
        return
    async with telegram_reminder_lock:
        client = pyrogram_manager.client
        account_id = getattr(getattr(client, 'me', None), 'id', None)
        scope = f'{TELEGRAM_COOLDOWN_SCOPE}:{account_id}' if account_id else TELEGRAM_COOLDOWN_SCOPE
        scopes = (TELEGRAM_COOLDOWN_SCOPE, scope) if account_id else (scope,)
        with SessionLocal() as db:
            now = datetime.now(timezone.utc)
            # Run before selecting sends, even if the independent PC job has not run yet.
            revoke_inherited_telegram_reminders(db)
            db.flush()
            # An independent worker keeps slow network requests away from desktop alerts.
            db.query(PlannerReminder).filter_by(channel='telegram', state='scheduled', text_version=0).update({'state': 'pending'})
            db.commit()
            if telegram_cooldown_active(db, scopes, now):
                return
            rows = ready_reminders(db, 'telegram', now).filter(or_(
                PlannerReminder.state.in_(['pending', 'uncertain', 'cancel_pending']),
                and_(PlannerReminder.state == 'scheduled', PlannerReminder.remind_at <= now.isoformat()),
            )).order_by(case((PlannerReminder.state == 'cancel_pending', 0), else_=1),
                        PlannerReminder.remind_at).limit(40).with_entities(PlannerReminder.id).all()
            for (reminder_id,) in rows:
                if pyrogram_manager.client is not client:
                    break
                try:
                    reminder = db.get(PlannerReminder, reminder_id, populate_existing=True)
                    if not reminder or reminder.state not in {'pending', 'scheduled', 'uncertain', 'cancel_pending'}:
                        continue
                    item = db.get(PlannerItem, reminder.item_id)
                    if not item:
                        continue
                    delay = await process_telegram(db, item, reminder, now)
                except FloodWait as error:
                    db.rollback()
                    reminder = db.get(PlannerReminder, reminder_id)
                    delay = max(1, error.value)
                except Exception as error:
                    defer_after_error(db, reminder_id, now, error)
                    continue
                if delay is not None:
                    pause_telegram_reminders(db, scope, reminder, delay)
                    break


async def process_reminders():
    await process_system_reminders()
    await process_telegram_reminders()


def init_scheduler(scheduler):
    from services.planner.google_sync import sync_google
    scheduler.add_job(process_system_reminders, 'interval', seconds=60, id='planner_reminders', replace_existing=True, max_instances=1, coalesce=True)
    scheduler.add_job(process_telegram_reminders, 'interval', seconds=60, id='planner_telegram_reminders', replace_existing=True, max_instances=1, coalesce=True)
    scheduler.add_job(sync_google, 'interval', seconds=60, id='planner_google', replace_existing=True, max_instances=1, coalesce=True)
