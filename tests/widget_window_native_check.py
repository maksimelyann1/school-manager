"""Isolated WinForms/WebView2 shell-style regression; no app DB or connected services."""
import ctypes
from ctypes import wintypes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import webview
from desktop_widgets import WidgetManager, displays

PAGE = b'''<!doctype html><html><body><input id="title" aria-label="Test title">
<button id="touch" onclick="this.textContent='clicked'">Test button</button></body></html>'''


class SyntheticBackend(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.end_headers()
        self.wfile.write(PAGE)

    def log_message(self, *_args):
        pass


def eventually(read, timeout=30, description='isolated widget'):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = read()
        if value:
            return value
        time.sleep(.1)
    raise AssertionError('Timed out waiting for ' + description)


def main():
    if sys.platform != 'win32':
        raise SystemExit('Requires Windows, WinForms and WebView2')
    backend = ThreadingHTTPServer(('127.0.0.1', 0), SyntheticBackend)
    threading.Thread(target=backend.serve_forever, daemon=True).start()
    base_url = f'http://127.0.0.1:{backend.server_port}'
    temporary = tempfile.TemporaryDirectory(prefix='school-manager-window-check-')
    logs, result = [], {'checks': {}, 'snapshots': {}}
    manager = WidgetManager(Path(temporary.name) / 'widgets.json', lambda *_: True, logs.append, base_url)
    host = webview.create_window('Isolated widget verification host', base_url, hidden=True)
    user = ctypes.WinDLL('user32', use_last_error=True)
    suffix = 'LongPtrW' if ctypes.sizeof(ctypes.c_void_p) == 8 else 'LongW'
    get_long = getattr(user, 'GetWindow' + suffix)
    get_long.argtypes, get_long.restype = [wintypes.HWND, ctypes.c_int], ctypes.c_ssize_t

    def check(name, condition):
        result['checks'][name] = bool(condition)
        if not condition:
            raise AssertionError(name)
        print(name, flush=True)

    def capture(window):
        captured = {}
        def read(form):
            handle = int(form.Handle.ToInt64())
            captured.update(handle=handle, exstyle=get_long(handle, -20), style=get_long(handle, -16),
                            taskbar=bool(form.ShowInTaskbar), border=int(form.FormBorderStyle),
                            opacity=float(form.Opacity), topmost=bool(form.TopMost), visible=bool(form.Visible))
        manager._native(window, read)
        return captured

    def widget_style(name, window):
        state = capture(window)
        result['snapshots'][name] = state
        check(name + '_excluded_from_alt_tab_and_taskbar', bool(state['exstyle'] & 0x80) and not state['exstyle'] & 0x40000)
        check(name + '_frameless_and_accepts_activation', state['border'] == 0 and not state['exstyle'] & 0x8000000)
        return state

    def await_widget(widget_id):
        window = manager.windows[widget_id]
        check('widget_loaded_' + str(len(result['snapshots'])), window.events.loaded.wait(30))
        eventually(lambda: widget_id in manager._native_forms, description='widget native form registration')
        eventually(lambda: capture(window)['visible'], description='widget visibility')
        result['snapshots']['loaded_dom'] = window.evaluate_js("({url: location.href, error: document.querySelector('.error-code')?.textContent.trim(), bridge: !!window.pywebview?.api})")
        eventually(lambda: window.evaluate_js("!!document.querySelector('#title') && !!window.pywebview?.api"), description='synthetic widget DOM/bridge')
        return window

    def run():
        try:
            check('host_loaded', host.events.loaded.wait(30))
            result['snapshots']['host_dom'] = host.evaluate_js("({url: location.href, error: document.querySelector('.error-code')?.textContent.trim()})")
            host_before = capture(host)
            manager.start()
            widget_id = manager.create('calendar')['widgets'][0]['id']
            window = await_widget(widget_id)
            initial = widget_style('initial', window)
            check('winforms_taskbar_disabled', not initial['taskbar'])
            manager.update(widget_id, {'opacity': 70, 'on_top': True})
            changed = widget_style('opacity_topmost', window)
            check('opacity_and_topmost_preserved', abs(changed['opacity'] - .7) < .01 and changed['topmost'])
            manager.update(widget_id, {'opacity': 100, 'on_top': False})
            widget_style('opacity_reset', window)

            def recreate(form):
                from System.Reflection import BindingFlags
                method = form.GetType().GetMethod('RecreateHandle', BindingFlags.Instance | BindingFlags.NonPublic)
                method.Invoke(form, None)
            before = capture(window)
            manager._native(window, recreate)
            after = widget_style('recreated_handle', window)
            check('real_winforms_handle_changed', before['handle'] != after['handle'])
            check('managed_taskbar_setting_survives_recreation', not after['taskbar'])
            eventually(lambda: window.evaluate_js("document.querySelector('#title').focus(); document.activeElement.id === 'title'"))
            check('webview_input_and_button_interactive', window.evaluate_js("document.querySelector('#title').value = 'synthetic'; document.querySelector('#touch').click(); document.querySelector('#touch').textContent === 'clicked' && document.querySelector('#title').value === 'synthetic'"))
            check('widget_bridge_responds', window.evaluate_js("window.pywebview.api.get_widget_state().then(s => { window.testBridgeId = s.widget.id; }); true"))
            eventually(lambda: window.evaluate_js('window.testBridgeId') == widget_id)
            work = displays()[0]['work']
            manager._native(window, lambda form: (setattr(form, 'Left', work['x'] + 60), setattr(form, 'Top', work['y'] + 60)))
            eventually(lambda: manager.applied[widget_id] == manager._bounds(window), description='saved native movement')
            before = manager._bounds(window)
            check('resize_allowed', manager.resize_delta(widget_id, 30, 20, window.evaluate_js('devicePixelRatio')))
            after = manager._bounds(window)
            result['snapshots'].update(before_resize=before, after_resize=after)
            check('resize_changes_geometry_without_moving', after['width'] > before['width'] and after['height'] > before['height'] and after['x'] == before['x'] and after['y'] == before['y'])
            manager._native(window, lambda form: (setattr(form, 'Left', before['x'] - 12), setattr(form, 'Top', before['y'] + 12)))
            eventually(lambda: manager._bounds(window)['x'] != before['x'])
            check('native_movement_remains_enabled', True)
            widget_style('after_move_resize', window)

            manager.update(widget_id, {'visible': False})
            check('hidden_widget_closed', window.events.closed.wait(10))
            eventually(lambda: widget_id not in manager._native_forms)
            manager.update(widget_id, {'visible': True})
            reopened = await_widget(widget_id)
            widget_style('reopened', reopened)
            check('reopened_widget_has_new_window', reopened is not window)
            host_after = capture(host)
            result['snapshots'].update(host_before=host_before, host_after=host_after)
            check('main_window_style_and_taskbar_unchanged', host_before['exstyle'] == host_after['exstyle'] and host_after['taskbar'] and host_before['handle'] == host_after['handle'])
            check('no_native_errors', not logs)
            result['ok'] = True
        except Exception as error:
            result.update(ok=False, error=f'{type(error).__name__}: {error}')
        finally:
            result['logs'] = logs
            manager.shutdown()
            host.destroy()

    try:
        webview.start(run, gui='edgechromium', private_mode=True)
    finally:
        backend.shutdown()
        backend.server_close()
        temporary.cleanup()
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get('ok') else 1


if __name__ == '__main__':
    raise SystemExit(main())
