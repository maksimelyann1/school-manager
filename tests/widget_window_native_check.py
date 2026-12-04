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
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import webview
from desktop_widgets import WidgetManager, displays

PAGE = b'''<!doctype html><html><head><link rel="stylesheet" href="/Widgets.css"></head>
<body><article class="desktop-widget">
<input id="title" aria-label="Test title"><button id="touch" onclick="this.textContent='clicked'">Test button</button>
<header id="drag" onpointerdown="event.preventDefault(); window.pywebview.api.begin_widget_drag()">Drag grip</header>
<div id="foreground" style="position:absolute;left:24px;top:70px;width:24px;height:24px;background:#0000ff"></div>
</article><script>
async function updatePanel() {
    const {widget} = await window.pywebview.api.get_widget_state();
    document.querySelector('.desktop-widget').style.setProperty('--widget-panel-opacity', widget.opacity / 100);
}
window.addEventListener('widget-settings-changed', updatePanel);
</script></body></html>'''
WIDGET_STYLE = ROOT / 'frontend' / 'src' / 'widgets' / 'Widgets.css'


class SyntheticBackend(BaseHTTPRequestHandler):
    def do_GET(self):
        css = self.path == '/Widgets.css'
        self.send_response(200)
        self.send_header('Content-Type', 'text/css; charset=utf-8' if css else 'text/html; charset=utf-8')
        self.end_headers()
        self.wfile.write(WIDGET_STYLE.read_bytes() if css else PAGE)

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
    user.GetDC.argtypes, user.GetDC.restype = [wintypes.HWND], wintypes.HDC
    user.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    user.WindowFromPoint.argtypes, user.WindowFromPoint.restype = [wintypes.POINT], wintypes.HWND
    user.GetAncestor.argtypes, user.GetAncestor.restype = [wintypes.HWND, wintypes.UINT], wintypes.HWND
    gdi = ctypes.WinDLL('gdi32')
    gdi.GetPixel.argtypes, gdi.GetPixel.restype = [wintypes.HDC, ctypes.c_int, ctypes.c_int], wintypes.COLORREF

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

    def panel_pixels(window):
        bounds = manager._bounds(window)
        x, y = bounds['x'], bounds['y']
        dpi = window.evaluate_js('devicePixelRatio')
        dc = user.GetDC(None)
        try:
            colors = []
            for left, top in [(90, 110), (0, 110), (36, 82)]:
                rgb = gdi.GetPixel(dc, x + round(left * dpi), y + round(top * dpi))
                colors.append(tuple((rgb >> shift) & 255 for shift in (0, 8, 16)))
            return colors
        finally:
            user.ReleaseDC(None, dc)

    def control_center(window, element_id):
        center = window.evaluate_js(f"""(() => {{
            const rect = document.getElementById('{element_id}').getBoundingClientRect();
            return [(rect.left + rect.width / 2) * devicePixelRatio, (rect.top + rect.height / 2) * devicePixelRatio];
        }})()""")
        bounds = manager._bounds(window)
        return wintypes.POINT(bounds['x'] + round(center[0]), bounds['y'] + round(center[1]))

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
            def move(window, x, y):
                manager._native(window, lambda form: (setattr(form, 'Left', x), setattr(form, 'Top', y)))

            check('host_loaded', host.events.loaded.wait(30))
            result['snapshots']['host_dom'] = host.evaluate_js("({url: location.href, error: document.querySelector('.error-code')?.textContent.trim()})")
            host_before = capture(host)
            manager.start()
            widget_id = manager.create('calendar')['widgets'][0]['id']
            window = await_widget(widget_id)
            initial = widget_style('initial', window)
            check('winforms_taskbar_disabled', not initial['taskbar'])
            work = displays()[0]['work']
            with patch.object(manager, '_drag_native', side_effect=lambda window: move(window, work['x'] + 220, work['y'] + 160)):
                manager.begin_drag(widget_id)
            bounds = manager._bounds(window)
            from System.Drawing import Rectangle
            def prepare_backdrop(form):
                form.Bounds = Rectangle(bounds['x'] - 12, bounds['y'] - 12, bounds['width'] + 24, bounds['height'] + 24)
                form.TopMost = True
            host.evaluate_js("document.body.replaceChildren(); document.body.style.margin = '0'; true")
            manager._native(host, prepare_backdrop)
            host.show()
            manager.update(widget_id, {'opacity': 70, 'on_top': True})
            changed = widget_style('opacity_topmost', window)
            check('native_opacity_stays_full_and_topmost_preserved', changed['opacity'] == 1 and changed['topmost'])
            eventually(lambda: window.evaluate_js("document.querySelector('.desktop-widget').style.getPropertyValue('--widget-panel-opacity')") == '0.7')
            for tint in ((0, 255, 0), (255, 255, 0)):
                host.evaluate_js(f"document.documentElement.style.background = 'rgb{tint}'; true")
                def blended(base):
                    return tuple(round(channel * .7 + behind * .3) for channel, behind in zip(base, tint))
                expected = [blended((17, 24, 39)), blended((71, 85, 105)), (0, 0, 255)]
                def composed():
                    actual = panel_pixels(window)
                    result['snapshots'][f'panel_pixels_{tint}'] = actual
                    return actual if all(abs(shown - target) <= 4 for color, reference in zip(actual, expected) for shown, target in zip(color, reference)) else None
                eventually(composed, timeout=5, description=f'panel/outline alpha over {tint}')
            check('only_panel_and_outline_change_with_backdrop', True)
            dpi = window.evaluate_js('devicePixelRatio')
            point = wintypes.POINT(bounds['x'] + round(90 * dpi), bounds['y'] + round(110 * dpi))
            def panel_receives_input():
                target = user.WindowFromPoint(point)
                root = user.GetAncestor(target, 2) if target else None
                result['snapshots']['translucent_hit_test'] = {'target': target, 'root': root}
                return root == changed['handle']
            check('translucent_panel_still_receives_input', eventually(panel_receives_input, timeout=5, description='panel hit test'))
            button = control_center(window, 'touch')
            cursor = wintypes.POINT()
            user.GetCursorPos(ctypes.byref(cursor))
            try:
                check('translucent_button_hit', user.GetAncestor(user.WindowFromPoint(button), 2) == changed['handle'])
                user.SetCursorPos(button.x, button.y)
                user.mouse_event(2, 0, 0, 0, 0)
                user.mouse_event(4, 0, 0, 0, 0)
                check('native_click_reaches_translucent_widget', eventually(lambda: window.evaluate_js("document.querySelector('#touch').textContent === 'clicked'"), timeout=5))
                window.evaluate_js("document.querySelector('#touch').textContent = 'Test button'; true")
            finally:
                user.SetCursorPos(cursor.x, cursor.y)

            def recreate(form):
                from System.Reflection import BindingFlags
                method = form.GetType().GetMethod('RecreateHandle', BindingFlags.Instance | BindingFlags.NonPublic)
                method.Invoke(form, None)
            before = capture(window)
            manager._native(window, recreate)
            after = widget_style('recreated_handle', window)
            check('real_winforms_handle_changed', before['handle'] != after['handle'])
            check('managed_taskbar_setting_survives_recreation', not after['taskbar'])
            eventually(composed, timeout=5, description='panel alpha survives HWND recreation')
            check('recreated_window_receives_input', user.GetAncestor(user.WindowFromPoint(button), 2) == after['handle'])
            grip = control_center(window, 'drag')
            before_drag = manager._bounds(window)
            try:
                check('native_drag_grip_hit', user.GetAncestor(user.WindowFromPoint(grip), 2) == after['handle'])
                user.SetCursorPos(grip.x, grip.y)
                with patch.object(manager, '_drag_native', wraps=manager._drag_native) as drag:
                    user.mouse_event(2, 0, 0, 0, 0)
                    eventually(lambda: drag.called, timeout=5, description='pointer reaches widget drag')
                    for step in range(1, 7):
                        user.SetCursorPos(grip.x + step * 12, grip.y + step * 8)
                        time.sleep(.06)
                    user.mouse_event(4, 0, 0, 0, 0)
            finally:
                user.mouse_event(4, 0, 0, 0, 0)
                user.SetCursorPos(cursor.x, cursor.y)
            def drag_saved():
                current = manager._bounds(window)
                return current if current != before_drag and manager.applied[widget_id] == current else None
            result['snapshots']['after_real_drag'] = eventually(drag_saved, timeout=5, description='real pointer drag and saved position')
            check('native_drag_moves_translucent_widget', True)
            host.hide()
            manager._native(host, lambda form: setattr(form, 'TopMost', host_before['topmost']))
            manager.update(widget_id, {'opacity': 100, 'on_top': False})
            widget_style('opacity_reset', window)
            eventually(lambda: window.evaluate_js("document.querySelector('#title').focus(); document.activeElement.id === 'title'"))
            check('webview_input_and_button_interactive', window.evaluate_js("document.querySelector('#title').value = 'synthetic'; document.querySelector('#touch').click(); document.querySelector('#touch').textContent === 'clicked' && document.querySelector('#title').value === 'synthetic'"))
            check('widget_bridge_responds', window.evaluate_js("window.pywebview.api.get_widget_state().then(s => { window.testBridgeId = s.widget.id; }); true"))
            eventually(lambda: window.evaluate_js('window.testBridgeId') == widget_id)
            before = manager._bounds(window)
            check('resize_allowed', manager.resize_delta(widget_id, 30, 20, window.evaluate_js('devicePixelRatio')))
            after = manager._bounds(window)
            result['snapshots'].update(before_resize=before, after_resize=after)
            check('resize_changes_geometry_without_moving', after['width'] > before['width'] and after['height'] > before['height'] and after['x'] == before['x'] and after['y'] == before['y'])
            move(window, before['x'] - 12, before['y'] + 12)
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
