import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from test_task_planner import PlannerFixture
from routers import planner_google
from services.planner import google_sync as google
from task_models import PlannerCalendar, PlannerConnection, PlannerItem, PlannerReminder, PlannerSyncJob


class GoogleAccountsTests(PlannerFixture):
    def setUp(self):
        super().setUp()
        self.first = self.connect()
        self.second_connection = PlannerConnection(id='account-2', account_id='other-sub', email='other@example.test', events_write=1)
        self.second = PlannerCalendar(connection_id='account-2', remote_id='other-calendar', name='Shared',
            visible=1, writable=0, access_role='reader')
        self.db.add_all([self.second_connection, self.second])
        self.db.commit()
        self.logging = patch('logger.log_event')
        self.logging.start()
        self.addCleanup(self.logging.stop)
        self.config = patch.object(planner_google, 'client_config', return_value={'client_id': 'fake.apps.googleusercontent.com'})
        self.config.start()
        self.addCleanup(self.config.stop)

    def api(self, values=None):
        return SimpleNamespace(pages=AsyncMock(return_value=(values or [], None)), close=AsyncMock(), request=AsyncMock())

    def test_status_contains_both_accounts_and_read_only_calendars_without_subjects(self):
        response = self.client.get('/api/planner/google/status')
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual({c['id'] for c in data['connections']}, {'account-1', 'account-2'})
        self.assertEqual(data['connection']['id'], 'account-1')
        shared = next(c for c in data['calendars'] if c['id'] == self.second.id)
        self.assertEqual((shared['connection_id'], shared['account_email'], shared['connection_state']),
                         ('account-2', 'other@example.test', 'connected'))
        self.assertFalse(shared['writable'])
        self.assertNotIn('google-sub', response.text)
        self.assertNotIn('other-sub', response.text)

    def test_oauth_new_account_preserves_existing_accounts_and_token_ownership(self):
        with patch.object(planner_google, 'SessionLocal', self.sessions), \
             patch.object(planner_google, 'load_token', return_value={'scope': planner_google.EVENTS_SCOPE}) as token:
            asyncio.run(planner_google.connected({'sub': 'third-sub', 'email': 'third@example.test'}))
        self.db.expire_all()
        self.assertEqual(self.db.query(PlannerConnection).filter_by(state='connected').count(), 3)
        token.assert_called_once_with('third-sub')

    def test_discovery_reads_all_accounts_and_keeps_hidden_choices(self):
        self.second.visible = 0
        self.db.commit()
        first_api = self.api([{'id': self.first.remote_id, 'summary': 'First', 'accessRole': 'owner'}])
        second_api = self.api([{'id': self.second.remote_id, 'summary': 'Shared renamed', 'accessRole': 'reader'},
                               {'id': 'new-shared', 'summary': 'New shared', 'accessRole': 'reader'}])
        with patch.object(planner_google, 'access_token', AsyncMock(side_effect=['first', 'second'])) as token, \
             patch.object(planner_google, 'GoogleAPI', side_effect=[first_api, second_api]):
            response = self.client.post('/api/planner/google/calendars')
        self.assertEqual(response.status_code, 200, response.text)
        self.db.expire_all()
        self.assertEqual(token.await_count, 2)
        self.assertFalse(self.second.visible)
        new_shared = self.db.query(PlannerCalendar).filter_by(remote_id='new-shared').one()
        self.assertEqual((new_shared.connection_id, new_shared.visible, new_shared.writable), ('account-2', 1, 0))
        first_api.close.assert_awaited_once()
        second_api.close.assert_awaited_once()

    def test_account_specific_discovery_does_not_use_primary_credentials(self):
        api = self.api([{'id': self.second.remote_id, 'accessRole': 'reader'}])
        with patch.object(planner_google, 'access_token', AsyncMock(return_value='fake')) as token, \
             patch.object(planner_google, 'GoogleAPI', return_value=api):
            response = self.client.post('/api/planner/google/calendars?connection_id=account-2')
        self.assertEqual(response.status_code, 200, response.text)
        token.assert_awaited_once_with('other-sub')

    def test_hiding_and_reenabling_second_account_calendar_restores_sync_cache(self):
        self.second.sync_token = 'cached'
        self.db.commit()
        self.assertEqual(self.client.patch(f'/api/planner/google/calendars/{self.second.id}', json={'visible': False}).status_code, 200)
        self.assertEqual(self.client.patch(f'/api/planner/google/calendars/{self.second.id}', json={'visible': True}).status_code, 200)
        self.db.expire_all()
        self.assertTrue(self.second.visible)
        self.assertIsNone(self.second.sync_token)
        self.assertIsNone(self.second_connection.next_sync_at)

    def test_disconnect_only_removes_selected_account_credentials(self):
        with patch.object(planner_google, 'delete_token') as delete:
            response = self.client.post('/api/planner/google/disconnect?connection_id=account-2')
        self.assertEqual(response.status_code, 200, response.text)
        delete.assert_called_once_with('other-sub')
        self.db.expire_all()
        self.assertEqual(self.db.get(PlannerConnection, 'account-1').state, 'connected')
        self.assertEqual(self.second_connection.state, 'disconnected')
        self.assertEqual(len(self.client.get('/api/planner/google/status').json()['calendars']), 1)

    def test_managed_calendar_creation_uses_requested_account(self):
        marker = planner_google.calendar_marker('other-sub')
        api = self.api([{'id': self.second.remote_id, 'description': marker, 'accessRole': 'owner'}])
        with patch.object(planner_google, 'access_token', AsyncMock(return_value='fake')) as token, \
             patch.object(planner_google, 'GoogleAPI', return_value=api):
            response = self.client.post('/api/planner/google/calendar?connection_id=account-2')
        self.assertEqual(response.status_code, 200, response.text)
        token.assert_awaited_once_with('other-sub')
        api.request.assert_not_awaited()
        self.db.refresh(self.second)
        self.assertTrue(self.second.managed)

    def test_background_sync_continues_after_other_account_token_is_revoked(self):
        api = self.api()
        pulled_ids = []
        async def pull_calendar(db, api, calendar):
            pulled_ids.append(calendar.id)
        async def token(account):
            if account == 'google-sub':
                raise google.HTTPException(401, 'Revoked')
            return 'fake'
        with patch.object(google, 'SessionLocal', self.sessions), \
             patch.object(google, 'access_token', side_effect=token), \
             patch.object(google, 'GoogleAPI', return_value=api), \
             patch.object(google, 'pull_calendar', AsyncMock(side_effect=pull_calendar)) as pull:
            result = asyncio.run(google.sync_google(force=True))
        self.assertEqual(result['state'], 'partial')
        self.assertEqual({r['connection_id']: r['state'] for r in result['connections']},
                         {'account-1': 'error', 'account-2': 'connected'})
        self.db.expire_all()
        self.assertEqual(self.db.get(PlannerConnection, 'account-1').state, 'reauth')
        self.assertEqual(self.second_connection.state, 'connected')
        self.assertEqual(pull.await_count, 1)
        self.assertEqual(pulled_ids, [self.second.id])

    def test_waiting_account_does_not_delay_due_account_and_explicit_sync_is_isolated(self):
        self.db.get(PlannerConnection, 'account-1').next_sync_at = '2099-01-01T00:00:00+00:00'
        self.db.commit()
        api = self.api()
        with patch.object(google, 'SessionLocal', self.sessions), \
             patch.object(google, 'access_token', AsyncMock(return_value='fake')) as token, \
             patch.object(google, 'GoogleAPI', return_value=api), \
             patch.object(google, 'pull_calendar', AsyncMock()):
            result = asyncio.run(google.sync_google())
            self.assertEqual(result['state'], 'connected')
            token.assert_awaited_once_with('other-sub')
            token.reset_mock()
            asyncio.run(google.sync_google(force=True, connection_id='account-2'))
            token.assert_awaited_once_with('other-sub')

    def test_account_cleanup_failure_does_not_block_the_next_account(self):
        first_api, second_api = self.api(), self.api()
        first_api.close.side_effect = OSError('Private details must not be logged')
        with patch.object(google, 'SessionLocal', self.sessions), \
             patch.object(google, 'access_token', AsyncMock(return_value='fake')), \
             patch.object(google, 'GoogleAPI', side_effect=[first_api, second_api]), \
             patch.object(google, 'pull_calendar', AsyncMock()):
            result = asyncio.run(google.sync_google(force=True))
        self.assertEqual(result['state'], 'partial')
        self.assertEqual(result['connections'][1]['state'], 'connected')
        second_api.close.assert_awaited_once()

    def test_unassigned_legacy_job_is_not_written_to_a_different_account(self):
        created = self.create(date='2030-01-01', google_enabled=True, google_calendar_id=self.first.id)
        self.db.expire_all()
        item = self.db.get(PlannerItem, created['id'])
        job = self.db.query(PlannerSyncJob).filter_by(item_id=item.id).one()
        item.google_calendar_id = item.google_connection_id = job.connection_id = None
        self.db.get(PlannerConnection, 'account-1').state = 'disconnected'
        self.second.managed = 1
        self.db.commit()
        api = self.api()
        with patch.object(google, 'SessionLocal', self.sessions), \
             patch.object(google, 'access_token', AsyncMock(return_value='fake')), \
             patch.object(google, 'GoogleAPI', return_value=api):
            result = asyncio.run(google.sync_google(force=True, connection_id='account-2'))
        self.assertEqual(result['state'], 'connected')
        api.request.assert_not_awaited()
        self.db.refresh(job)
        self.assertIsNone(job.connection_id)
        self.assertEqual(job.state, 'error')

    def test_manual_sync_continues_other_accounts_after_discovery_failure(self):
        first_api = self.api()
        first_api.pages.side_effect = google.GoogleError(503)
        second_api = self.api([{'id': self.second.remote_id, 'accessRole': 'reader'}])
        with patch.object(planner_google, 'access_token', AsyncMock(return_value='fake')), \
             patch.object(planner_google, 'GoogleAPI', side_effect=[first_api, second_api]), \
             patch.object(planner_google, 'sync_google', AsyncMock(return_value={'state': 'connected'})) as sync:
            response = self.client.post('/api/planner/google/sync')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['state'], 'partial')
        sync.assert_awaited_once_with(force=True, connection_id='account-2')

    def test_new_account_discovers_and_imports_its_calendars_during_background_sync(self):
        with patch.object(planner_google, 'SessionLocal', self.sessions), \
             patch.object(planner_google, 'load_token', return_value={'scope': planner_google.EVENTS_SCOPE}):
            asyncio.run(planner_google.connected({'sub': 'third-sub', 'email': 'third@example.test'}))
        self.db.expire_all()
        account = self.db.query(PlannerConnection).filter_by(account_id='third-sub').one()
        self.assertIsNone(account.next_sync_at)
        start = datetime.now(timezone.utc) + timedelta(days=1)
        event = {'id': 'remote', 'etag': 'v1', 'summary': 'New account event',
                 'start': {'dateTime': start.isoformat()},
                 'end': {'dateTime': (start + timedelta(hours=1)).isoformat()}}
        api = self.api()
        api.pages.side_effect = [google.GoogleError(503),
            ([{'id': 'new-shared', 'summary': 'New shared', 'accessRole': 'reader'}], None), ([event], 'new-token')]
        with patch.object(google, 'SessionLocal', self.sessions), \
             patch.object(google, 'access_token', AsyncMock(return_value='fake')) as token, \
             patch.object(google, 'GoogleAPI', return_value=api):
            result = asyncio.run(google.sync_google(connection_id=account.id))
            self.assertEqual(result['state'], 'error')
            self.db.expire_all()
            self.assertEqual(account.state, 'connected')
            self.assertIsNotNone(account.next_sync_at)
            account.next_sync_at = None
            self.db.commit()
            result = asyncio.run(google.sync_google(connection_id=account.id))
        self.assertEqual(result['state'], 'connected')
        self.assertEqual([call.args for call in token.await_args_list], [('third-sub',), ('third-sub',)])
        calendar = self.db.query(PlannerCalendar).filter_by(connection_id=account.id).one()
        self.assertEqual((calendar.visible, calendar.writable, calendar.sync_token), (1, 0, 'new-token'))
        item = self.db.query(PlannerItem).one()
        self.assertEqual((item.title, item.google_calendar_id, item.read_only), ('New account event', calendar.id, 1))

    def test_read_only_first_import_initializes_reminder_policy(self):
        start = datetime.now(timezone.utc) + timedelta(days=1)
        event = {'id': 'remote', 'etag': 'v1', 'summary': 'Shared event',
                 'start': {'dateTime': start.isoformat()},
                 'end': {'dateTime': (start + timedelta(hours=1)).isoformat()}}
        asyncio.run(google.pull_calendar(self.db, self.api([event]), self.second))
        item = self.db.query(PlannerItem).one()
        self.assertEqual((item.source, item.read_only, item.google_connection_id), ('google', 1, 'account-2'))
        reminder = self.db.query(PlannerReminder).one()
        self.assertEqual((reminder.item_id, reminder.channel, reminder.remind_at, reminder.state),
                         (item.id, 'system', start.isoformat(), 'pending'))

    def test_hidden_shared_calendar_imports_for_reminders_but_stays_hidden(self):
        self.second.visible = 0
        free_busy = PlannerCalendar(connection_id='account-2', remote_id='free-busy', name='Free busy',
                                    access_role='freeBusyReader', visible=0)
        self.db.add(free_busy)
        self.db.commit()
        start = datetime.now(timezone.utc) + timedelta(days=1)
        event = {'id': 'hidden-event', 'etag': 'v1', 'summary': 'Hidden event',
                 'start': {'dateTime': start.isoformat()},
                 'end': {'dateTime': (start + timedelta(hours=1)).isoformat()}}
        api = self.api([event])
        with patch.object(google, 'SessionLocal', self.sessions), \
             patch.object(google, 'access_token', AsyncMock(return_value='fake')), \
             patch.object(google, 'GoogleAPI', return_value=api):
            result = asyncio.run(google.sync_google(force=True, connection_id='account-2'))
        self.assertEqual(result['state'], 'connected')
        api.pages.assert_awaited_once()
        self.assertEqual(api.pages.await_args.args[0], google.event_path(self.second))
        item = self.db.query(PlannerItem).one()
        self.assertEqual((item.title, item.google_connection_id, item.read_only), ('Hidden event', 'account-2', 1))
        reminder = self.db.query(PlannerReminder).one()
        self.assertEqual((reminder.item_id, reminder.channel, reminder.state), (item.id, 'system', 'pending'))
        response = self.client.get('/api/tasks', params={'bucket': 'calendar', 'start': start.date().isoformat(),
            'end': (start.date() + timedelta(days=2)).isoformat()})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn('Hidden event', response.text)

    def test_disconnected_or_unknown_calendar_account_cannot_be_selected(self):
        self.second_connection.state = 'disconnected'
        self.db.commit()
        response = self.client.patch(f'/api/planner/google/calendars/{self.second.id}', json={'visible': True})
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.client.post('/api/planner/google/calendar?connection_id=unknown').status_code, 404)
