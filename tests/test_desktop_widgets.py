from copy import deepcopy
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from desktop_widget_layout import remember_position, resolve_position, validate_change
from desktop_widgets import WidgetManager, WidgetApi

SCREENS = [
    {'id': 'primary', 'primary': True, 'scale': 1, 'work': {'x': 0, 'y': 0, 'width': 1920, 'height': 1040}},
    {'id': 'left', 'scale': 1.5, 'work': {'x': -2560, 'y': 0, 'width': 2560, 'height': 1400}},
    {'id': 'right', 'scale': 1, 'work': {'x': 1920, 'y': -400, 'width': 1920, 'height': 1040}},
]


class NativeEvent:
    def __init__(self):
        self.handlers = []

    def __iadd__(self, handler):
        self.handlers.append(handler)
        return self

    def __isub__(self, handler):
        self.handlers.remove(handler)
        return self

    def emit(self, form):
        for handler in self.handlers:
            handler(form, None)


def native_form():
    return SimpleNamespace(HandleCreated=NativeEvent(), ShowInTaskbar=True, IsDisposed=False,
                           IsHandleCreated=True, BeginInvoke=lambda action: action())


class WidgetPlacementTests(unittest.TestCase):
    def widget(self, bounds):
        return {'kind': 'calendar', 'size': 'regular', 'position': remember_position(bounds, SCREENS)}

    def test_three_monitors_negative_coordinates_and_scale(self):
        for bounds in ({'x': -2300, 'y': 200, 'width': 570, 'height': 780}, {'x': 2100, 'y': -300, 'width': 380, 'height': 520}):
            widget = self.widget(bounds)
            self.assertEqual(resolve_position(widget, SCREENS), bounds)

    def test_missing_monitor_fallback_does_not_change_preference(self):
        widget = self.widget({'x': -2300, 'y': 200, 'width': 570, 'height': 780})
        saved = deepcopy(widget)
        fallback = resolve_position(widget, [SCREENS[0]])
        self.assertGreaterEqual(fallback['x'], 0)
        self.assertEqual(widget, saved)
        self.assertEqual(resolve_position(widget, SCREENS)['x'], -2300)

    def test_reordered_screens_and_changed_resolution(self):
        widget = self.widget({'x': -2300, 'y': 200, 'width': 570, 'height': 780})
        altered = deepcopy(SCREENS)
        altered[1]['work'] = {'x': 4000, 'y': 0, 'width': 1920, 'height': 1040}
        altered[1]['scale'] = 1
        bounds = resolve_position(widget, list(reversed(altered)))
        self.assertGreaterEqual(bounds['x'], 4000)
        self.assertLessEqual(bounds['x'] + bounds['width'], 5920)
        self.assertEqual(bounds['width'], 380)

    def test_legacy_display_number_matches_connected_monitor(self):
        bounds = {'x': -2300, 'y': 200, 'width': 570, 'height': 780}
        widget = self.widget(bounds)
        widget['position']['display_id'] = r'\\.\display2'
        monitors = deepcopy(SCREENS)
        monitors[1]['device'] = r'\\.\DISPLAY2'
        self.assertEqual(resolve_position(widget, monitors), bounds)

    def test_tiny_work_area_is_fully_visible(self):
        widget = {'size': 'large', 'position': None}
        bounds = resolve_position(widget, [{'id': 'tiny', 'work': {'x': 0, 'y': 0, 'width': 300, 'height': 350}}])
        self.assertEqual(bounds, {'x': 0, 'y': 0, 'width': 300, 'height': 350})

    def test_custom_size_survives_loading_and_lock(self):
        widget = self.widget({'x': 50, 'y': 60, 'width': 400, 'height': 600})
        widget.update(visible=True, locked=False, on_top=False, opacity=85)
        updated = validate_change(widget, {'size': 'regular', 'locked': True})
        self.assertEqual(updated['position']['width'], 400)
        self.assertEqual(widget['locked'], False)

    def test_invalid_changes_rejected(self):
        widget = {'size': 'regular'}
        for values in ({'opacity': 0}, {'opacity': True}, {'locked': 1}, {'size': 'huge'}, {'url': 'https://example.com'}):
            with self.assertRaises(ValueError): validate_change(widget, values)


class WidgetPersistenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / 'widgets.json'
        self.logs = []
        self.displays = patch('desktop_widgets.displays', return_value=SCREENS)
        self.displays.start()

    def tearDown(self):
        self.displays.stop(); self.temp.cleanup()

    def manager(self):
        manager = WidgetManager(self.path, lambda *_: True, self.logs.append)
        manager._show = lambda widget: None
        return manager

    def attach_test_window(self, manager, widget_id, bounds):
        current = bounds.copy()
        manager.windows[widget_id] = SimpleNamespace(
            events=SimpleNamespace(shown=SimpleNamespace(is_set=lambda: True)),
            move=lambda x, y: current.update(x=x, y=y),
            resize=lambda width, height: current.update(width=width, height=height),
            evaluate_js=lambda expression: None,
            destroy=lambda: None,
        )
        manager._bounds = lambda window: current.copy()
        return current

    def test_create_settings_persist_and_remove(self):
        manager = self.manager()
        widget = manager.create('calendar')['widgets'][0]
        manager.update(widget['id'], {'opacity': 70, 'locked': True, 'display_id': 'left'})
        restored = self.manager()
        self.assertEqual(restored.widgets[0]['opacity'], 70)
        self.assertEqual(restored.widgets[0]['position']['display_id'], 'left')
        restored.remove(widget['id'])
        self.assertEqual(self.manager().widgets, [])

    def test_corrupt_settings_preserved_before_new_configuration(self):
        self.path.write_text('not json', encoding='utf-8')
        manager = self.manager()
        self.assertIn('Початковий файл збережено', manager.snapshot()['error'])
        self.assertEqual(self.path.read_text(), 'not json')
        manager.create('agenda')
        backup = next(self.path.parent.glob('widgets-unreadable-*.json'))
        self.assertEqual(backup.read_text(), 'not json')
        self.assertEqual(len(self.manager().widgets), 1)

    def test_custom_dimensions_restored_from_file(self):
        manager = self.manager()
        manager.create('calendar')
        manager.widgets[0]['position'] = remember_position({'x': 50, 'y': 60, 'width': 400, 'height': 600}, SCREENS)
        manager._save()
        self.assertEqual(self.manager().widgets[0]['position']['width'], 400)

    def test_limits_and_invalid_monitor_do_not_damage_config(self):
        manager = self.manager()
        widget = manager.create('agenda')['widgets'][0]
        before = self.path.read_text()
        with self.assertRaises(ValueError): manager.update(widget['id'], {'display_id': 'missing'})
        with self.assertRaises(ValueError): manager.update(widget['id'], {'opacity': 101})
        self.assertEqual(self.path.read_text(), before)
        for _ in range(7): manager.create('agenda')
        with self.assertRaises(ValueError): manager.create('calendar')
        self.assertEqual(len(json.loads(self.path.read_text())['widgets']), 8)

    def test_late_close_does_not_remove_reopened_window_state(self):
        manager = self.manager()
        widget = manager.create('calendar')['widgets'][0]
        old_window, new_window = object(), object()
        manager.windows[widget['id']] = new_window
        manager.applied[widget['id']] = {'x': 30, 'y': 40}
        manager._closed(widget['id'], old_window)
        self.assertIs(manager.windows[widget['id']], new_window)
        self.assertEqual(manager.applied[widget['id']], {'x': 30, 'y': 40})
        self.assertTrue(manager._find(widget['id'])['visible'])

    def test_native_action_errors_logged_without_private_arguments(self):
        manager = self.manager()
        manager.open_target = lambda **kwargs: kwargs
        api = WidgetApi(manager, '11111111111111111111111111111111')
        self.assertEqual(api.open_widget_lesson(12), {'lesson_id': 12})
        self.assertEqual(api.open_widget_schedule(), {'schedule': True})
        with self.assertRaises(ValueError): api.update_widget({'opacity': 0})
        self.assertEqual(self.logs, ['Не вдалося змінити віджет: ValueError'])

    def test_resize_delta_respects_renderer_dpi_without_moving_origin(self):
        manager = self.manager()
        widget_id = manager.create('calendar')['widgets'][0]['id']
        manager.windows[widget_id] = object()
        manager._bounds = lambda window: {'x': 50, 'y': 60, 'width': 400, 'height': 500}
        manager._place = lambda widget_id: None
        before = self.path.read_text()
        self.assertFalse(manager.resize_delta(widget_id, 0, 0, 1.25))
        self.assertEqual(self.path.read_text(), before)
        self.assertTrue(manager.resize_delta(widget_id, 40, 30, 1.25))
        bounds = resolve_position(manager._find(widget_id), SCREENS)
        self.assertEqual(bounds, {'x': 50, 'y': 60, 'width': 450, 'height': 538})
        with self.assertRaises(ValueError): manager.resize_delta(widget_id, float('nan'), 10, 1.25)

    def test_locked_widget_returns_after_disconnect_and_restart(self):
        monitors = deepcopy(SCREENS)
        monitors[1].update(id=r'\\?\DISPLAY#LEFT', device=r'\\.\DISPLAY2')
        manager = self.manager()
        widget_id = manager.create('calendar')['widgets'][0]['id']
        origin = {'x': -2300, 'y': 200, 'width': 570, 'height': 780}
        manager._find(widget_id)['position'] = remember_position(origin, monitors)
        current = self.attach_test_window(manager, widget_id, origin)
        with patch('desktop_widgets.sys.platform', 'linux'), patch('desktop_widgets.displays', return_value=monitors) as active:
            manager.update(widget_id, {'locked': True})
            saved = self.path.read_text()
            active.return_value = [monitors[0], monitors[2]]
            with patch('desktop_widgets.threading.Timer') as timer:
                manager._display_changed()
                timer.call_args.args[1]()
            self.assertTrue(manager.snapshot(widget_id)['widget']['display_missing'])
            self.assertEqual(current, resolve_position(manager._find(widget_id), [monitors[0]]))
            manager.shutdown()
            self.assertEqual(self.path.read_text(), saved)

            restarted = self.manager()
            current = self.attach_test_window(restarted, widget_id, current)
            restarted._restore_positions()
            self.assertGreaterEqual(current['x'], 0)
            self.assertTrue(restarted._find(widget_id)['locked'])
            # Windows can reassign the display number while retaining the monitor interface path.
            returned = {**monitors[1], 'device': r'\\.\DISPLAY4', 'id': monitors[1]['id'].lower()}
            active.return_value = [monitors[0], returned, monitors[2]]
            with patch('desktop_widgets.threading.Timer') as timer:
                restarted._display_changed()
                timer.call_args.args[1]()
            self.assertEqual(current, origin)
            widget = restarted.snapshot(widget_id)['widget']
            self.assertFalse(widget['display_missing'])
            self.assertEqual(widget['position']['display_id'], returned['id'])
            self.assertEqual(self.path.read_text(), saved)

    def test_system_move_and_lock_on_fallback_preserve_monitor(self):
        manager = self.manager()
        widget_id = manager.create('calendar')['widgets'][0]['id']
        origin = {'x': -2300, 'y': 200, 'width': 570, 'height': 780}
        position = remember_position(origin, SCREENS)
        manager._find(widget_id)['position'] = position
        current = self.attach_test_window(manager, widget_id, origin)
        with patch('desktop_widgets.sys.platform', 'linux'), patch('desktop_widgets.displays', return_value=[SCREENS[0]]):
            manager.applied[widget_id] = origin
            current.update(x=50, y=60, width=380, height=520)
            manager._moved(widget_id)
            self.assertNotIn(widget_id, manager.timers)
            self.assertTrue(manager.resize_delta(widget_id, 20, 30, 1))
            resized = {**position, 'width': 400, 'height': 550}
            manager.update(widget_id, {'locked': True})
            self.assertEqual(self.manager()._find(widget_id)['position'], resized)

    def test_user_drag_saves_position_unless_displays_change(self):
        manager = self.manager()
        widget_id = manager.create('calendar')['widgets'][0]['id']
        current = self.attach_test_window(manager, widget_id, {'x': 500, 'y': 400, 'width': 380, 'height': 520})
        destination = {'x': -2300, 'y': 200, 'width': 570, 'height': 780}
        with patch('desktop_widgets.sys.platform', 'win32'), patch('desktop_widgets.displays', return_value=SCREENS) as active:
            with patch.object(manager, '_drag_native', side_effect=lambda window: current.update(destination)):
                self.assertTrue(manager.begin_drag(widget_id))
            saved = self.path.read_text()
            self.assertEqual(self.manager()._find(widget_id)['position'], remember_position(destination, SCREENS))

            def interrupt_drag(window):
                active.return_value = [SCREENS[0]]
                current.update(x=500, y=400, width=380, height=520)

            with patch.object(manager, '_drag_native', side_effect=interrupt_drag), patch.object(manager, '_display_changed') as restore:
                manager.begin_drag(widget_id)
            restore.assert_called_once_with()
            self.assertEqual(self.path.read_text(), saved)

    def test_widget_shell_style_prepared_before_show(self):
        manager = self.manager()
        widget_id = manager.create('calendar')['widgets'][0]['id']
        form = native_form()
        order = []
        window = SimpleNamespace(show=lambda: order.append(('show', form.ShowInTaskbar)))
        manager.windows[widget_id] = window
        manager._native = lambda window, action: action(form)
        manager._place = lambda widget_id: None
        manager._bounds = lambda window: {'x': 50, 'y': 60, 'width': 400, 'height': 500}
        with (patch('desktop_widgets._set_widget_window_style', side_effect=lambda form: order.append(('style', form.ShowInTaskbar))),
              patch('desktop_widgets._extend_widget_frame', side_effect=lambda form: order.append(('glass', form.ShowInTaskbar)))):
            manager._ready(widget_id)
        self.assertEqual(order, [('style', False), ('glass', False), ('show', False)])
        self.assertEqual(self.logs, [])

    def test_recreated_widget_handle_reapplies_style_without_duplicate_hooks(self):
        manager = self.manager()
        window = object()
        form = native_form()
        manager._native = lambda window, action: action(form)
        with (patch('desktop_widgets._set_widget_window_style') as style,
              patch('desktop_widgets._extend_widget_frame') as glass,
              patch.dict(sys.modules, {'System': SimpleNamespace(Action=lambda action: action)})):
            manager._prepare_native('calendar', window)
            manager._prepare_native('calendar', window)
            self.assertEqual(len(form.HandleCreated.handlers), 1)
            style.reset_mock()
            glass.reset_mock()
            form.HandleCreated.emit(form)
            self.assertEqual(style.call_count, 2)
            style.assert_called_with(form)
            self.assertEqual(glass.call_count, 2)
            glass.assert_called_with(form)

    def test_closed_widget_releases_hook_without_changing_reopened_widget(self):
        manager = self.manager()
        old_window, new_window = object(), object()
        old_form, form = native_form(), native_form()
        manager._native = lambda window, action: action(old_form if window is old_window else form)
        with patch('desktop_widgets._set_widget_window_style'), patch('desktop_widgets._extend_widget_frame'):
            manager._prepare_native('calendar', old_window)
            manager._prepare_native('calendar', new_window)
        self.assertEqual(old_form.HandleCreated.handlers, [])
        manager._closed('calendar', old_window)
        self.assertEqual(len(form.HandleCreated.handlers), 1)
        self.assertIs(manager._native_forms['calendar'][0], new_window)
        manager._closed('calendar', new_window)
        self.assertEqual(form.HandleCreated.handlers, [])
        self.assertNotIn('calendar', manager._native_forms)

    def test_handle_style_failure_is_logged_without_raising_in_winforms_event(self):
        manager = self.manager()
        form = native_form()
        manager._native = lambda window, action: action(form)
        with (patch('desktop_widgets._set_widget_window_style') as style,
              patch('desktop_widgets._extend_widget_frame'),
              patch.dict(sys.modules, {'System': SimpleNamespace(Action=lambda action: action)})):
            manager._prepare_native('calendar', object())
            style.side_effect = OSError('private native details')
            form.HandleCreated.emit(form)
        self.assertEqual(self.logs, ['Віджети: стиль вікна, OSError'] * 2)

    def test_windows_shutdown_preserves_widget_visibility_and_notifies_app(self):
        """При вимкненні Windows закриття вікна віджета не повинно записувати visible=False у widgets.json."""
        shutdown_called = []
        manager = WidgetManager(
            self.path,
            lambda *_: True,
            self.logs.append,
            on_system_shutdown=lambda: shutdown_called.append(True),
        )
        manager._show = lambda widget: None
        widget = manager.create('calendar')['widgets'][0]
        window = object()
        form = native_form()
        form.FormClosing = NativeEvent()
        manager.windows[widget['id']] = window
        manager._native = lambda w, action: action(form)
        with patch('desktop_widgets._set_widget_window_style'), patch('desktop_widgets._extend_widget_frame'):
            manager._prepare_native(widget['id'], window)

        # Імітуємо WindowsShutDown -> FormClosing -> подальше _closed
        for handler in list(form.FormClosing.handlers):
            handler(form, SimpleNamespace(CloseReason='WindowsShutDown'))
        manager._closed(widget['id'], window)

        self.assertEqual(shutdown_called, [True])
        self.assertTrue(manager.stopping)
        # У збереженому файлі widgets.json віджет залишився visible=True!
        reloaded = self.manager()
        self.assertTrue(reloaded.widgets[0]['visible'])

    def test_widget_remembers_separate_coordinates_per_display(self):
        """На кожному екрані віджет зберігає власні координати (наприклад, справа на головному й зліва на другому)."""
        manager = self.manager()
        widget_id = manager.create('calendar')['widgets'][0]['id']
        window = SimpleNamespace(evaluate_js=lambda *_: None)
        manager.windows[widget_id] = window
        manager._place = lambda *_: None

        primary_right = {'x': 1500, 'y': 100, 'width': 380, 'height': 520}
        side_left = {'x': 1940, 'y': 80, 'width': 380, 'height': 520}
        current = {'x': 100, 'y': 100, 'width': 380, 'height': 520}
        manager._bounds = lambda w: dict(current)

        with patch('desktop_widgets.sys.platform', 'win32'), patch('desktop_widgets.displays', return_value=SCREENS):
            # 1. Ставимо віджет справа на головному екрані (SCREENS[0])
            with patch.object(manager, '_drag_native', side_effect=lambda w: current.update(primary_right)):
                manager.begin_drag(widget_id)
            pos_primary = manager._find(widget_id)['position']
            self.assertEqual(pos_primary['display_id'], SCREENS[0]['id'])
            self.assertGreater(pos_primary['u'], 0.8)

            # 2. Перетягуємо віджет зліва на другий екран (SCREENS[2] — правий монітор)
            with patch.object(manager, '_drag_native', side_effect=lambda w: current.update(side_left)):
                manager.begin_drag(widget_id)
            pos_side = manager._find(widget_id)['position']
            self.assertEqual(pos_side['display_id'], SCREENS[2]['id'])
            self.assertLess(pos_side['u'], 0.2)

            # 3. Перемикаємо назад на головний екран -> повертається саме справа!
            manager.update(widget_id, {'display_id': SCREENS[0]['id']})
            restored_primary = manager._find(widget_id)['position']
            self.assertEqual(restored_primary['display_id'], SCREENS[0]['id'])
            self.assertAlmostEqual(restored_primary['u'], pos_primary['u'], places=4)

            # 4. Перемикаємо на другий екран -> повертається саме зліва!
            manager.update(widget_id, {'display_id': SCREENS[2]['id']})
            restored_side = manager._find(widget_id)['position']
            self.assertEqual(restored_side['display_id'], SCREENS[2]['id'])
            self.assertAlmostEqual(restored_side['u'], pos_side['u'], places=4)

        # 5. Якщо другий екран від'єднати — на головному віджет стає саме в координати головного (справа)!
        reloaded = self.manager()
        fallback_bounds = resolve_position(reloaded._find(widget_id), [SCREENS[0]])
        self.assertGreater(fallback_bounds['x'], 1400)


if __name__ == '__main__': unittest.main()
