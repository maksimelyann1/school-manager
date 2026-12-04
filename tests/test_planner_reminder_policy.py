import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from pyrogram.errors import FloodWait
from test_task_planner import PlannerFixture
from routers import planner_reminders
from services.planner import google_sync, reminders
from services.planner.items import utc_now
from services.planner.reminder_policy import reconcile_calendar_reminders, reconcile_item_reminders
from task_models import PlannerCalendar, PlannerConnection, PlannerItem, PlannerReminder, PlannerReminderOverride, PlannerSyncJob


class ReminderPolicyTests(PlannerFixture):
    def setUp(self):
        super().setUp()
        self.client.app.include_router(planner_reminders.router, prefix='/api')

    def event(self, **values):
        return self.create(kind='event', date='2030-01-02', time='12:00', **values)

    def rows(self, item_id):
        self.db.expire_all()
        return self.db.query(PlannerReminder).filter_by(item_id=item_id).order_by(PlannerReminder.remind_at).all()

    def test_default_creation_is_atomic_and_idempotent(self):
        request_id = str(uuid4())
        item = self.event(request_id=request_id)
        self.event(request_id=request_id)
        rows = self.rows(item['id'])
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0].channel, rows[0].remind_at), ('system', '2030-01-02T10:00:00+00:00'))
        self.assertTrue(item['reminder_preferences_inherited'])
        bad = self.client.post('/api/tasks', json={'title': 'Невалідна', 'kind': 'event', 'date': '2030-01-03',
            'reminder_preferences': {'minutes_before': -1}})
        self.assertEqual(bad.status_code, 422)
        self.assertEqual(self.db.query(PlannerItem).count(), 1)

    def test_explicit_disabled_and_edit_preserves_override(self):
        item = self.event(reminder_preferences={'system': False, 'telegram': False, 'minutes_before': 15})
        self.assertEqual(self.rows(item['id']), [])
        result = self.client.patch('/api/tasks/' + item['id'], json={'revision': 1, 'title': 'Інша назва'})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()['reminder_preferences'], item['reminder_preferences'])
        self.assertEqual(self.rows(item['id']), [])

    def test_dated_task_reminders_are_opt_in(self):
        self.client.put('/api/planner/reminder-settings', json={'defaults': {'telegram': True}})
        item = self.create(date='2030-01-02', time='12:00')
        self.assertEqual(item['reminder_preferences'], {'system': False, 'telegram': False, 'minutes_before': 0})
        self.assertEqual(self.rows(item['id']), [])

    def test_telegram_preset_never_schedules_existing_new_or_imported_events_by_itself(self):
        existing = self.event()
        shared = self.connect(managed=False)
        response = self.client.put('/api/planner/reminder-settings', json={
            'defaults': {'telegram': True},
            'calendars': [{'calendar_id': shared.id, 'preferences': {'telegram': True}}],
        })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()['defaults']['telegram'])
        self.assertTrue(response.json()['calendars'][0]['effective']['telegram'])
        added = self.event()
        google_sync.apply_remote(self.db, shared, {'id': 'shared', 'etag': 'v1', 'summary': 'Імпортована подія',
            'start': {'date': '2030-01-03'}, 'end': {'date': '2030-01-04'}})
        reconcile_calendar_reminders(self.db)
        self.db.commit()
        for item_id in (existing['id'], added['id'], self.db.query(PlannerItem).filter_by(source='google').one().id):
            self.assertEqual([row.channel for row in self.rows(item_id)], ['system'])
            self.assertFalse(self.client.get(f'/api/tasks/{item_id}').json()['reminder_preferences']['telegram'])

    def test_telegram_opt_in_does_not_freeze_desktop_or_timing_defaults(self):
        item = self.event(reminder_preferences={'telegram': True})
        self.assertEqual(item['reminder_preferences_override'], {'telegram': True})
        response = self.client.put('/api/planner/reminder-settings', json={
            'defaults': {'system': False, 'telegram': False, 'minutes_before': 30},
        })
        self.assertEqual(response.status_code, 200, response.text)
        active = [row for row in self.rows(item['id']) if row.state == 'pending']
        self.assertEqual([(row.channel, row.remind_at) for row in active], [('telegram', '2030-01-02T09:30:00+00:00')])

    def test_manual_request_can_reuse_a_cancelled_inherited_telegram_slot(self):
        item = self.event()
        stale = PlannerReminder(item_id=item['id'], channel='telegram', remind_at='2030-01-02T10:00:00+00:00',
                                generated=1, state='cancelled', updated_at=utc_now())
        self.db.add(stale)
        self.db.commit()
        response = self.client.post(f"/api/tasks/{item['id']}/reminders", json={
            'revision': 1, 'channel': 'telegram', 'date': '2030-01-02', 'time': '12:00'
        })
        self.assertEqual(response.status_code, 200, response.text)
        reconcile_calendar_reminders(self.db)
        self.db.commit()
        telegram = next(row for row in self.rows(item['id']) if row.channel == 'telegram')
        self.assertEqual((telegram.id, telegram.generated, telegram.state), (stale.id, 0, 'pending'))

    def test_edit_follows_event_time_preserves_channel_and_identity(self):
        item = self.event(reminder_preferences={'system': True, 'telegram': True, 'minutes_before': 15})
        identities = {row.channel: row.id for row in self.rows(item['id'])}
        response = self.client.patch('/api/tasks/' + item['id'], json={'revision': 1,
            'date': '2030-01-03', 'time': '14:00', 'end_time': '14:30'})
        self.assertEqual(response.status_code, 200, response.text)
        rows = self.rows(item['id'])
        self.assertEqual(len(rows), 2)
        self.assertEqual({row.channel: row.id for row in rows}, identities)
        self.assertEqual({row.remind_at for row in rows}, {'2030-01-03T11:45:00+00:00'})

    def test_calendar_defaults_and_event_override_precedence(self):
        calendar = self.connect()
        result = self.client.put('/api/planner/reminder-settings', json={
            'defaults': {'system': False, 'telegram': False, 'minutes_before': 20, 'all_day_time': '08:30'},
            'calendars': [{'calendar_id': calendar.id, 'preferences': {'system': True, 'telegram': False,
                'minutes_before': 10, 'all_day_time': '10:00'}}]})
        self.assertEqual(result.status_code, 200, result.text)
        local = self.event()
        self.assertEqual(self.rows(local['id']), [])
        synced = self.event(google_enabled=True, google_calendar_id=calendar.id)
        self.assertEqual(self.rows(synced['id'])[0].remind_at, '2030-01-02T09:50:00+00:00')
        explicit = self.event(google_enabled=True, google_calendar_id=calendar.id,
            reminder_preferences={'system': False, 'telegram': True, 'minutes_before': 5})
        self.assertEqual([(row.channel, row.remind_at) for row in self.rows(explicit['id'])],
                         [('telegram', '2030-01-02T09:55:00+00:00')])
        self.client.put('/api/planner/reminder-settings', json={'calendars': [{'calendar_id': calendar.id, 'preferences': None}]})
        self.assertEqual(self.rows(synced['id'])[0].state, 'cancelled')

    def test_all_day_uses_configured_local_clock(self):
        result = self.client.put('/api/planner/reminder-settings', json={'defaults': {
            'system': True, 'telegram': False, 'minutes_before': 30, 'all_day_time': '08:15'}})
        self.assertEqual(result.status_code, 200)
        item = self.create(kind='event', date='2030-06-02')
        self.assertEqual(self.rows(item['id'])[0].remind_at, '2030-06-02T04:45:00+00:00')
        self.assertEqual(self.client.put('/api/planner/reminder-settings', json={'defaults': {'all_day_time': '25:00'}}).status_code, 422)

    def test_readonly_import_local_preferences_do_not_enqueue_google_write(self):
        calendar = self.connect(managed=False)
        google_sync.apply_remote(self.db, calendar, {'id': 'foreign', 'etag': 'v1', 'summary': 'Чужий календар',
            'start': {'dateTime': '2030-01-02T12:00:00+02:00'}, 'end': {'dateTime': '2030-01-02T13:00:00+02:00'}})
        self.db.commit()
        reconcile_calendar_reminders(self.db)
        self.db.commit()
        item = self.db.query(PlannerItem).one()
        self.assertTrue(item.read_only)
        self.assertEqual(len(self.rows(item.id)), 1)
        result = self.client.put(f'/api/tasks/{item.id}/reminder-preferences', json={'revision': item.revision,
            'reminder_preferences': {'system': False, 'telegram': False, 'minutes_before': 0}})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(self.db.query(PlannerSyncJob).count(), 0)
        self.assertEqual(self.rows(item.id)[0].state, 'cancelled')
        self.assertEqual(self.client.patch(f'/api/tasks/{item.id}', json={'revision': result.json()['revision'], 'title': 'Змінити'}).status_code, 403)

    def test_second_account_and_shared_calendar_duplicate_suppression(self):
        first = self.connect(managed=False)
        connection = PlannerConnection(id='account-two', account_id='second', email='second@example.test')
        second = PlannerCalendar(connection_id=connection.id, remote_id=first.remote_id, name='Спільний', visible=1)
        self.db.add_all([connection, second]); self.db.commit()
        payload = {'id': 'same', 'etag': 'v1', 'summary': 'Спільний урок',
                   'start': {'date': '2030-01-02'}, 'end': {'date': '2030-01-03'}}
        google_sync.apply_remote(self.db, first, payload)
        google_sync.apply_remote(self.db, second, payload)
        self.db.commit()
        reconcile_calendar_reminders(self.db); self.db.commit()
        self.assertEqual(self.db.query(PlannerReminder).filter_by(state='pending').count(), 1)
        first.visible = 0
        second.visible = 0
        reconcile_calendar_reminders(self.db); self.db.commit()
        self.assertEqual(self.db.query(PlannerReminder).filter_by(state='pending').count(), 1)
        self.db.get(PlannerConnection, first.connection_id).state = 'disconnected'
        reconcile_calendar_reminders(self.db); self.db.commit()
        pending = self.db.query(PlannerReminder).filter_by(state='pending').one()
        self.assertEqual(self.db.get(PlannerItem, pending.item_id).google_calendar_id, second.id)
        connection.state = 'disconnected'
        reconcile_calendar_reminders(self.db); self.db.commit()
        self.assertEqual(self.db.query(PlannerReminder).filter_by(state='pending').count(), 0)

    def test_recurrence_wall_clock_dst_and_repeat_reconcile(self):
        item = self.create(kind='event', date='2026-03-28', time='11:00', recurrence=['RRULE:FREQ=DAILY;COUNT=3'])
        stored = self.db.get(PlannerItem, item['id'])
        now = datetime(2026, 3, 27, tzinfo=timezone.utc)
        reconcile_item_reminders(self.db, stored, now); self.db.commit()
        reconcile_item_reminders(self.db, stored, now); self.db.commit()
        self.assertEqual([row.remind_at for row in self.rows(item['id'])],
            ['2026-03-28T09:00:00+00:00', '2026-03-29T08:00:00+00:00', '2026-03-30T08:00:00+00:00'])

    def test_occurrence_override_changes_only_one_repeat(self):
        item = self.create(kind='event', date='2030-01-02', time='12:00', recurrence=['RRULE:FREQ=DAILY;COUNT=3'])
        stored = self.db.get(PlannerItem, item['id'])
        now = datetime(2030, 1, 1, tzinfo=timezone.utc)
        reconcile_item_reminders(self.db, stored, now); self.db.commit()
        result = self.client.put('/api/tasks/' + item['id'] + '/reminder-preferences', json={'revision': 1,
            'occurrence_key': '2030-01-03T10:00:00+00:00', 'reminder_preferences': {
                'system': False, 'telegram': False, 'minutes_before': 0}})
        self.assertEqual(result.status_code, 200, result.text)
        self.db.expire_all()
        reconcile_item_reminders(self.db, self.db.get(PlannerItem, item['id']), now); self.db.commit()
        rows = self.rows(item['id'])
        self.assertEqual([row.occurrence_key for row in rows if row.state == 'pending'],
                         ['2030-01-02T10:00:00+00:00', '2030-01-04T10:00:00+00:00'])

    def test_google_cancelled_exception_suppresses_master_occurrence(self):
        calendar = self.connect(managed=False)
        google_sync.apply_remote(self.db, calendar, {'id': 'series', 'etag': 'v1', 'summary': 'Серія',
            'start': {'dateTime': '2030-01-02T12:00:00+02:00', 'timeZone': 'Europe/Kyiv'},
            'end': {'dateTime': '2030-01-02T13:00:00+02:00'}, 'recurrence': ['RRULE:FREQ=DAILY;COUNT=3']})
        self.db.commit()
        google_sync.apply_remote(self.db, calendar, {'id': 'cancelled-instance', 'etag': 'v2', 'status': 'cancelled',
            'recurringEventId': 'series', 'originalStartTime': {'dateTime': '2030-01-03T12:00:00+02:00'}})
        self.db.commit()
        reconcile_calendar_reminders(self.db, datetime(2030, 1, 1, tzinfo=timezone.utc)); self.db.commit()
        self.assertEqual(self.db.query(PlannerReminder).filter_by(state='pending').count(), 2)

        with (patch.object(reminders, 'SessionLocal', self.sessions),
              patch.object(reminders, 'datetime', wraps=datetime) as clock,
              patch.object(reminders, 'utc_now', side_effect=lambda: clock.now.return_value.isoformat()),
              patch.object(reminders, 'show_system_notification', return_value=True) as show):
            for day in (2, 3, 4, 4):
                clock.now.return_value = datetime(2030, 1, day, 10, tzinfo=timezone.utc)
                asyncio.run(reminders.process_system_reminders())
        self.assertEqual([call.args[1] for call in show.call_args_list], ['Серія', 'Серія'])
        self.assertEqual(self.db.query(PlannerReminder).filter_by(state='sent').count(), 2)

    def test_telegram_deferrals_do_not_block_desktop_alerts(self):
        now = datetime(2030, 1, 2, 10, tzinfo=timezone.utc)
        item = self.event(reminder_preferences={'system': True, 'telegram': True, 'minutes_before': 0})
        self.db.add_all([PlannerReminder(item_id=item['id'], channel='telegram',
            remind_at=(now - timedelta(minutes=index + 1)).isoformat(), next_attempt_at=(now + timedelta(days=1)).isoformat(),
            updated_at=utc_now()) for index in range(205)])
        self.db.commit()
        with (patch.object(reminders, 'SessionLocal', self.sessions),
              patch.object(reminders, 'datetime', wraps=datetime) as clock,
              patch.object(reminders, 'show_system_notification', return_value=True) as show,
              patch.object(reminders, 'process_telegram', AsyncMock(return_value=None)) as telegram,
              patch.object(reminders, 'pyrogram_manager', SimpleNamespace(is_connected=True, client=object()))):
            clock.now.return_value = now
            asyncio.run(reminders.process_reminders())
        show.assert_called_once()
        telegram.assert_awaited_once()

    def test_restart_does_not_repeat_desktop_notification(self):
        now = datetime.now(timezone.utc)
        item = self.create(kind='event', date=now.date().isoformat(), time=now.strftime('%H:%M'), timezone='UTC')
        with patch.object(reminders, 'SessionLocal', self.sessions), patch.object(reminders, 'show_system_notification', return_value=True) as show:
            asyncio.run(reminders.process_reminders())
            asyncio.run(reminders.process_reminders())
        self.assertEqual(show.call_count, 1)
        self.assertEqual(self.rows(item['id'])[0].state, 'sent')


class CleanTelegramReminderTests(PlannerFixture):
    def setUp(self):
        super().setUp()
        created = self.create(date='2030-01-02', time='12:00')
        self.item = self.db.get(PlannerItem, created['id'])
        self.reminder = PlannerReminder(item_id=self.item.id, channel='telegram', remind_at='2030-01-02T10:00:00+00:00', updated_at=utc_now())
        self.db.add(self.reminder); self.db.commit()
        self.now = datetime(2030, 1, 1, tzinfo=timezone.utc)
        self.telegram = SimpleNamespace(get_me=AsyncMock(return_value=SimpleNamespace(id=123)), resolve_peer=AsyncMock(return_value=object()), invoke=AsyncMock())

    def process(self):
        async def queued(label, action, **kwargs):
            return await action()
        with patch.object(reminders, 'pyrogram_manager', SimpleNamespace(is_connected=True, client=self.telegram)), patch.object(reminders.telegram_send_queue, 'run', side_effect=queued):
            asyncio.run(reminders.process_telegram(self.db, self.item, self.reminder, self.now))

    def test_uncertain_clean_text_reconciles_by_persisted_request(self):
        self.telegram.invoke.side_effect = TimeoutError()
        self.process()
        self.assertNotIn('Нагадування №', self.reminder.message_text)
        message = SimpleNamespace(id=77, message=self.reminder.message_text, date=int(datetime.fromisoformat(self.reminder.remind_at).timestamp()))
        self.telegram.invoke.side_effect = [SimpleNamespace(messages=[message])]
        self.process()
        self.assertEqual(self.reminder.scheduled_message_id, 77)
        self.assertEqual(self.reminder.state, 'scheduled')
        self.assertEqual(type(self.telegram.invoke.call_args.args[0]).__name__, 'GetScheduledHistory')

    def test_legacy_marker_recovers_and_edit_removes_footer(self):
        self.reminder.state, self.reminder.random_id = 'uncertain', '123'
        self.db.commit()
        old = SimpleNamespace(id=88, message='Старий текст\nНагадування №' + self.reminder.id[:12])
        self.telegram.invoke.side_effect = [SimpleNamespace(messages=[old]), SimpleNamespace(updates=[])]
        self.process()
        request = self.telegram.invoke.call_args.args[0]
        self.assertEqual((type(request).__name__, request.id), ('EditMessage', 88))
        self.assertNotIn('Нагадування №', request.message)

    def test_ambiguous_history_never_resends(self):
        self.telegram.invoke.side_effect = TimeoutError()
        self.process()
        target = int(datetime.fromisoformat(self.reminder.remind_at).timestamp())
        self.telegram.invoke.reset_mock()
        self.telegram.invoke.side_effect = None
        self.telegram.invoke.return_value = SimpleNamespace(messages=[
            SimpleNamespace(id=n, message=self.reminder.message_text, date=target) for n in (77, 88)])
        self.process()
        self.assertEqual(self.telegram.invoke.call_count, 1)
        self.assertEqual(self.reminder.state, 'uncertain')

    def test_scheduled_history_flood_wait_pauses_all_telegram_reminders_until_deadline(self):
        self.reminder.state, self.reminder.generated = 'cancel_pending', 1
        self.reminder.account_id, self.reminder.scheduled_message_id = '123', 70
        manual = PlannerReminder(item_id=self.item.id, channel='telegram', state='uncertain',
            account_id='123', remind_at='2030-01-03T10:00:00+00:00', updated_at=utc_now())
        self.db.add(manual)
        self.db.commit()
        self.telegram.me = SimpleNamespace(id=123)
        self.telegram.invoke.side_effect = FloodWait(720)

        with (patch.object(reminders, 'SessionLocal', self.sessions),
              patch.object(reminders, 'datetime', wraps=datetime) as clock,
              patch.object(reminders, 'log_event') as log,
              patch.object(reminders, 'pyrogram_manager', SimpleNamespace(is_connected=True, client=self.telegram)) as manager):
            clock.now.return_value = self.now
            asyncio.run(reminders.process_telegram_reminders())
            self.telegram.invoke.assert_awaited_once()
            self.telegram.get_me.assert_not_awaited()
            self.assertIsInstance(self.telegram.invoke.call_args.args[0].peer, reminders.raw.types.InputPeerSelf)
            log.assert_called_once()
            self.db.refresh(self.reminder)
            self.db.refresh(manual)
            deadline = self.now + timedelta(seconds=720)
            self.assertEqual((self.reminder.state, self.reminder.attempts, self.reminder.next_attempt_at),
                             ('cancel_pending', 0, deadline.isoformat()))
            self.assertIsNone(manual.next_attempt_at)

            # A new client for the same account still observes the persisted pause.
            restarted = SimpleNamespace(me=self.telegram.me, invoke=AsyncMock(return_value=SimpleNamespace(messages=[])))
            manager.client = restarted
            clock.now.return_value = deadline - timedelta(seconds=1)
            asyncio.run(reminders.process_telegram_reminders())
            restarted.invoke.assert_not_awaited()

            clock.now.return_value = deadline
            asyncio.run(reminders.process_telegram_reminders())
            self.assertEqual(restarted.invoke.await_count, 2)
        self.db.refresh(self.reminder)
        self.db.refresh(manual)
        self.assertEqual((self.reminder.state, manual.state), ('cancelled', 'uncertain'))

    def test_send_flood_wait_preserves_pending_reminder_and_stops_batch(self):
        manual = PlannerReminder(item_id=self.item.id, channel='telegram',
            remind_at='2030-01-03T10:00:00+00:00', updated_at=utc_now())
        self.db.add(manual)
        self.db.commit()
        self.telegram.me = SimpleNamespace(id=123)
        self.telegram.invoke.side_effect = FloodWait(480)

        async def queued(label, action, **kwargs):
            return await action()

        with (patch.object(reminders, 'SessionLocal', self.sessions),
              patch.object(reminders, 'datetime', wraps=datetime) as clock,
              patch.object(reminders, 'log_event'),
              patch.object(reminders, 'pyrogram_manager', SimpleNamespace(is_connected=True, client=self.telegram)),
              patch.object(reminders.telegram_send_queue, 'run', side_effect=queued)):
            clock.now.return_value = self.now
            asyncio.run(reminders.process_telegram_reminders())
        self.telegram.invoke.assert_awaited_once()
        request = self.telegram.invoke.call_args.args[0]
        self.assertEqual(type(request).__name__, 'SendMessage')
        self.db.refresh(self.reminder)
        self.db.refresh(manual)
        self.assertEqual((self.reminder.state, self.reminder.attempts), ('pending', 0))
        self.assertEqual(self.reminder.random_id, str(request.random_id))
        self.assertEqual(self.reminder.next_attempt_at, (self.now + timedelta(seconds=480)).isoformat())
        self.assertIsNone(manual.random_id)

    def test_first_telegram_tick_cleans_only_inherited_rows(self):
        self.reminder.generated, self.reminder.state = 1, 'scheduled'
        self.reminder.account_id, self.reminder.scheduled_message_id = '123', 70
        self.reminder.text_version = 1
        future = '2030-01-03T10:00:00+00:00'
        pending = PlannerReminder(item_id=self.item.id, channel='telegram', remind_at=future, generated=1, updated_at=utc_now())
        manual = PlannerReminder(item_id=self.item.id, channel='telegram', remind_at='2030-01-04T10:00:00+00:00',
            account_id='123', scheduled_message_id=71, text_version=1, state='scheduled', updated_at=utc_now())
        explicit_item = self.create(kind='event', date='2030-01-05', time='12:00', reminder_preferences={'telegram': True})
        explicit = self.db.query(PlannerReminder).filter_by(item_id=explicit_item['id'], channel='telegram').one()
        explicit.account_id, explicit.scheduled_message_id, explicit.text_version, explicit.state = '123', 72, 1, 'scheduled'
        occurrence = PlannerReminder(item_id=explicit_item['id'], channel='telegram', remind_at='2030-01-06T10:00:00+00:00',
            generated=1, occurrence_key='2030-01-06', account_id='123', scheduled_message_id=73,
            text_version=1, state='scheduled', updated_at=utc_now())
        self.db.add_all((pending, manual, occurrence, PlannerReminderOverride(item_id=explicit_item['id'],
            occurrence_key='2030-01-06', preferences='{"telegram":false}')))
        self.db.commit()
        self.telegram.invoke.side_effect = lambda request, **kwargs: SimpleNamespace(
            messages=[SimpleNamespace(id=value) for value in (70, 71, 72, 73)], updates=[])

        async def queued(label, action, **kwargs):
            return await action()

        with (patch.object(reminders, 'SessionLocal', self.sessions),
              patch.object(reminders, 'pyrogram_manager', SimpleNamespace(is_connected=True, client=self.telegram)),
              patch.object(reminders.telegram_send_queue, 'run', side_effect=queued)):
            asyncio.run(reminders.process_telegram_reminders())
        requests = [call.args[0] for call in self.telegram.invoke.call_args_list]
        self.assertEqual([type(request).__name__ for request in requests], [
            'GetScheduledHistory', 'DeleteScheduledMessages', 'GetScheduledHistory', 'DeleteScheduledMessages'])
        self.assertEqual([request.id for request in requests if type(request).__name__ == 'DeleteScheduledMessages'], [[70], [73]])
        self.db.expire_all()
        self.assertEqual([row.state for row in (self.reminder, pending, manual, explicit, occurrence)],
                         ['cancelled', 'cancelled', 'scheduled', 'scheduled', 'cancelled'])

    def test_inherited_cleanup_does_not_delete_an_unverified_text_match_or_access_wrong_account(self):
        self.reminder.generated, self.reminder.state, self.reminder.random_id = 1, 'cancel_pending', '1234'
        self.reminder.account_id = '123'
        self.reminder.message_text, self.reminder.message_schedule_at = 'Збіг тексту', self.reminder.remind_at
        self.db.commit()
        target = int(datetime.fromisoformat(self.reminder.remind_at).timestamp())
        self.telegram.invoke.return_value = SimpleNamespace(messages=[SimpleNamespace(id=77, message='Збіг тексту', date=target)])
        self.process()
        self.assertIsNone(self.reminder.scheduled_message_id)
        self.assertEqual(self.reminder.state, 'cancel_pending')
        self.assertEqual(type(self.telegram.invoke.call_args.args[0]).__name__, 'GetScheduledHistory')

        self.telegram.invoke.reset_mock()
        self.telegram.get_me.return_value = SimpleNamespace(id=456)
        self.reminder.scheduled_message_id = 77
        self.db.commit()
        self.process()
        self.telegram.invoke.assert_not_awaited()
        self.assertEqual(self.reminder.state, 'cancel_pending')
