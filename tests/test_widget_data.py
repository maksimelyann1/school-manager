from datetime import datetime, timedelta
from unittest.mock import patch
from test_task_planner import PlannerFixture
from models import Group, ParentReportLesson, ParentReportRun, ParentReportSettings
from routers import widgets
from routers.parents_report import KYIV_TZ
from services.planner import google_sync


class WidgetDataTests(PlannerFixture):
    def test_widgets_do_not_change_google_active_interval(self):
        self.create(title='Справа')
        with patch.object(google_sync, 'touch_activity') as activity:
            response = self.client.get('/api/tasks?bucket=undated&track_activity=false')
            self.assertEqual(response.status_code, 200)
            self.assertEqual(len(response.json()['items']), 1)
            activity.assert_not_called()
            self.client.get('/api/tasks?bucket=undated')
            activity.assert_called_once()

    def test_pauses_postponements_and_next_week_are_preserved(self):
        now = datetime(2026, 10, 11, 18, tzinfo=KYIV_TZ)
        self.db.add_all([
            ParentReportLesson(group_name='Минув сьогодні', day='НД', start_time='10:00'),
            ParentReportLesson(group_name='Пауза', day='НД', start_time='19:00', is_paused=1),
            ParentReportLesson(group_name='Перенесено', day='НД', start_time='19:00', postponed_start_at=(now + timedelta(days=10)).isoformat()),
        ])
        self.db.commit()
        with patch.object(widgets, 'datetime') as clock, patch('routers.parents_report._today_kyiv', return_value=now.date()):
            clock.now.return_value = now
            items = widgets.upcoming_lessons(self.db)['items']
        self.assertEqual([item['title'] for item in items], ['Минув сьогодні', 'Перенесено'])
        self.assertEqual(items[0]['start'], '2026-10-18T10:00:00+03:00')
        self.assertEqual(items[1]['start'], (now + timedelta(days=10)).isoformat())
        self.assertEqual(self.db.query(ParentReportLesson).count(), 3)

    def test_reports_widget_reads_pending_queue_without_saving_settings_or_mappings(self):
        self.client.app.include_router(widgets.router, prefix='/api')
        start = datetime.now(KYIV_TZ).replace(hour=10, minute=0, second=0, microsecond=0) - timedelta(days=1)
        lesson_date = start.date().isoformat()
        due = ParentReportLesson(group_name='Очікує звіту', postponed_start_at=start.isoformat())
        sent = ParentReportLesson(group_name='Надіслано', postponed_start_at=start.isoformat())
        uncertain = ParentReportLesson(group_name='Доставку не підтверджено', postponed_start_at=start.isoformat())
        paused = ParentReportLesson(group_name='На паузі', postponed_start_at=start.isoformat(), is_paused=1)
        self.db.add_all([due, sent, uncertain, paused, Group(name=due.group_name, telegram_id='test-chat')])
        self.db.flush()
        for lesson, status in [(sent, 'success'), (uncertain, 'uncertain')]:
            self.db.add(ParentReportRun(lesson_group_name=lesson.group_name, lesson_id=lesson.id,
                lesson_date=lesson_date, status=status, created_at=start.isoformat()))
        self.db.commit()

        response = self.client.get('/api/widgets/reports')
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual(data['count'], 2)
        self.assertFalse(data['auto_enabled'])
        by_id = {item['id']: item for item in data['items']}
        self.assertEqual(set(by_id), {due.id, uncertain.id})
        self.assertEqual(by_id[due.id], {
            'id': due.id, 'title': due.group_name, 'date': lesson_date, 'end_time': '11:30',
            'delivery_status': None, 'manual_required': False, 'mapping_ready': True,
        })
        self.assertEqual(by_id[uncertain.id]['delivery_status'], 'uncertain')
        self.assertEqual(self.db.query(ParentReportSettings).count(), 0)
        self.db.refresh(due)
        self.assertIsNone(due.telegram_group_id)
