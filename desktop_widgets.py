"""Frameless WebView2 widgets sharing the application's existing backend."""
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import sys
import threading
from uuid import uuid4

from desktop_widget_layout import (
    KINDS, SIZES, choose_display, find_display, get_display_position,
    is_valid_position, remember_position, remember_resized_position,
    resolve_position, store_display_position, validate_change,
)


def _set_widget_window_style(form):
    """Hide only this widget from the Windows taskbar and Alt+Tab."""
    user = ctypes.WinDLL('user32', use_last_error=True)
    suffix = 'LongPtrW' if ctypes.sizeof(ctypes.c_void_p) == 8 else 'LongW'
    get_style = getattr(user, 'GetWindow' + suffix)
    set_style = getattr(user, 'SetWindow' + suffix)
    get_style.argtypes, get_style.restype = [wintypes.HWND, ctypes.c_int], ctypes.c_ssize_t
    set_style.argtypes, set_style.restype = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t], ctypes.c_ssize_t
    handle = int(form.Handle.ToInt64())
    ctypes.set_last_error(0)
    style = get_style(handle, -20)
    if not style and ctypes.get_last_error():
        raise ctypes.WinError(ctypes.get_last_error())
    desired = (style | 0x80) & ~0x40000  # WS_EX_TOOLWINDOW, without WS_EX_APPWINDOW.
    if desired != style:
        ctypes.set_last_error(0)
        if not set_style(handle, -20, desired) and ctypes.get_last_error():
            raise ctypes.WinError(ctypes.get_last_error())
        user.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT]
        # Refresh cached frame styles without moving, raising or activating the widget.
        if not user.SetWindowPos(handle, None, 0, 0, 0, 0, 0x37):
            raise ctypes.WinError(ctypes.get_last_error())


def _extend_widget_frame(form):
    from System.Drawing import Color
    # The pywebview color key makes the WebView2 host pass mouse input through.
    form.TransparencyKey = Color.Empty
    form.BackColor = Color.Black
    try:
        dwm = ctypes.WinDLL('dwmapi')
        dwm.DwmExtendFrameIntoClientArea.argtypes = [wintypes.HWND, ctypes.POINTER(ctypes.c_int)]
        margins = (ctypes.c_int * 4)(-1, -1, -1, -1)
        if dwm.DwmExtendFrameIntoClientArea(int(form.Handle.ToInt64()), margins):
            raise RuntimeError('DWM frame extension failed')
    except (OSError, RuntimeError):
        form.BackColor = Color.FromArgb(17, 24, 39)
        raise


def widget_action(manager, method, *args, **kwargs):
    try:
        return getattr(manager, method)(*args, **kwargs)
    except Exception as error:
        labels = {'snapshot': 'прочитати віджети', 'create': 'створити віджет', 'update': 'змінити віджет',
                  'remove': 'видалити віджет', 'resize': 'змінити розмір', 'resize_delta': 'змінити розмір', 'begin_drag': 'перемістити віджет', 'open_target': 'відкрити запис'}
        manager.log(f"Не вдалося {labels[method]}: {type(error).__name__}")
        if isinstance(error, ValueError):
            raise
        raise RuntimeError('Не вдалося виконати дію віджета. Спробуйте ще раз.') from error


def displays():
    if sys.platform != 'win32':
        import webview
        return [{'id': str(i), 'name': f'Екран {i + 1}', 'primary': i == 0, 'scale': 1,
                 'work': {'x': s.x, 'y': s.y, 'width': s.width, 'height': s.height}} for i, s in enumerate(webview.screens)]
    user = ctypes.WinDLL('user32', use_last_error=True)
    class MonitorInfo(ctypes.Structure):
        _fields_ = [('cbSize', wintypes.DWORD), ('monitor', wintypes.RECT), ('work', wintypes.RECT), ('flags', wintypes.DWORD), ('device', wintypes.WCHAR * 32)]
    class DisplayDevice(ctypes.Structure):
        _fields_ = [('cb', wintypes.DWORD), ('name', wintypes.WCHAR * 32), ('label', wintypes.WCHAR * 128), ('flags', wintypes.DWORD), ('identifier', wintypes.WCHAR * 128), ('key', wintypes.WCHAR * 128)]
    result = []
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HANDLE, wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.LPARAM)
    user.GetMonitorInfoW.argtypes = [wintypes.HANDLE, ctypes.POINTER(MonitorInfo)]
    user.EnumDisplayDevicesW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(DisplayDevice), wintypes.DWORD]
    def collect(monitor, _dc, _rect, _data):
        info = MonitorInfo(); info.cbSize = ctypes.sizeof(info)
        if not user.GetMonitorInfoW(monitor, ctypes.byref(info)):
            return True
        device = DisplayDevice(); device.cb = ctypes.sizeof(device)
        user.EnumDisplayDevicesW(info.device, 0, ctypes.byref(device), 1)
        scale = 1
        try:
            dpi_x, dpi_y = wintypes.UINT(), wintypes.UINT()
            shcore = ctypes.WinDLL('shcore')
            shcore.GetDpiForMonitor.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.POINTER(wintypes.UINT), ctypes.POINTER(wintypes.UINT)]
            if shcore.GetDpiForMonitor(monitor, 0, ctypes.byref(dpi_x), ctypes.byref(dpi_y)) == 0:
                scale = dpi_x.value / 96
        except (OSError, AttributeError):
            pass
        result.append({'id': device.identifier or info.device, 'device': info.device,
                       'name': device.label or info.device, 'primary': bool(info.flags & 1), 'scale': scale,
                       'work': {'x': info.work.left, 'y': info.work.top, 'width': info.work.right - info.work.left, 'height': info.work.bottom - info.work.top}})
        return True
    callback = callback_type(collect)
    user.EnumDisplayMonitors(None, None, callback, 0)
    return sorted(result, key=lambda display: (not display['primary'], display['work']['x'], display['work']['y']))


class WidgetApi:
    def __init__(self, manager, widget_id):
        self._manager, self._id = manager, widget_id

    def get_widget_state(self):
        return widget_action(self._manager, 'snapshot', self._id)

    def update_widget(self, changes):
        return widget_action(self._manager, 'update', self._id, changes)

    def hide_widget(self):
        return widget_action(self._manager, 'update', self._id, {'visible': False})

    def open_widget_target(self, date=None, item_id=None):
        return widget_action(self._manager, 'open_target', date, item_id)

    def open_widget_lesson(self, lesson_id):
        return widget_action(self._manager, 'open_target', lesson_id=lesson_id)

    def open_widget_schedule(self):
        return widget_action(self._manager, 'open_target', schedule=True)

    def open_widget_report(self, lesson_id=None, lesson_date=None):
        return widget_action(self._manager, 'open_target', lesson_id=lesson_id, date=lesson_date, reports=True)

    def begin_widget_drag(self):
        return widget_action(self._manager, 'begin_drag', self._id)

    def resize_widget(self, delta_x, delta_y, pixel_ratio):
        return widget_action(self._manager, 'resize_delta', self._id, delta_x, delta_y, pixel_ratio)


class WidgetManager:
    def __init__(self, path, open_target, log, base_url='http://127.0.0.1:8001', create_window=None, on_system_shutdown=None):
        import webview
        self.path = Path(path)
        self.open_target, self.log, self.base_url = open_target, log, base_url
        self.create_window = create_window or webview.create_window
        self.on_system_shutdown = on_system_shutdown
        self.windows, self.timers, self.applied, self.widgets = {}, {}, {}, []
        self._native_forms = {}
        self.lock = threading.RLock()
        self.stopping, self.started = False, False
        self.display_timer = None
        self._display_handler = None
        self._session_ending_handler = None
        self.load_error = None
        self._load()

    def _load(self):
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding='utf-8'))
            if data.get('version') != 1 or not isinstance(data.get('widgets'), list) or len(data['widgets']) > 8:
                raise ValueError('Некоректний формат')
            ids = set()
            for row in data['widgets']:
                if row['kind'] not in KINDS or len(row['id']) != 32 or any(c not in '0123456789abcdef' for c in row['id']) or row['id'] in ids:
                    raise ValueError('Некоректний віджет')
                ids.add(row['id'])
                validated = validate_change(row, {key: row[key] for key in ('visible', 'locked', 'on_top', 'opacity', 'size')})
                position = validated.get('position')
                if position:
                    if not is_valid_position(position):
                        raise ValueError('Некоректна позиція')
                raw_by_display = validated.get('positions_by_display')
                if raw_by_display is not None:
                    if not isinstance(raw_by_display, dict):
                        raise ValueError('Некоректна карта позицій')
                    cleaned = {}
                    for disp_key, disp_pos in raw_by_display.items():
                        if isinstance(disp_key, str) and is_valid_position(disp_pos):
                            cleaned[disp_key] = dict(disp_pos)
                    validated['positions_by_display'] = cleaned
                if position:
                    store_display_position(validated, position)
                self.widgets.append(validated)
        except Exception as error:
            self.widgets = []
            self.load_error = 'Не вдалося прочитати налаштування віджетів. Початковий файл збережено.'
            self.log(f'Віджети: читання налаштувань, {type(error).__name__}')

    def _save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.load_error and self.path.exists():
            backup = self.path.with_name(f'widgets-unreadable-{uuid4().hex[:8]}.json')
            os.replace(self.path, backup)
            self.load_error = None
        temporary = self.path.with_suffix('.tmp')
        temporary.write_text(json.dumps({'version': 1, 'widgets': self.widgets}, ensure_ascii=False, indent=2), encoding='utf-8')
        os.replace(temporary, self.path)

    def _find(self, widget_id):
        widget = next((w for w in self.widgets if w['id'] == widget_id), None)
        if widget is None:
            raise ValueError('Віджет уже видалено')
        return widget

    def snapshot(self, widget_id=None):
        with self.lock:
            values = json.loads(json.dumps(self.widgets))
            monitors = displays()
            for widget in values:
                widget['opened'] = widget['id'] in self.windows
                position = widget.get('position')
                monitor = find_display(monitors, position['display_id']) if position else None
                widget['display_missing'] = bool(position and monitor is None)
                if monitor:
                    position['display_id'] = monitor['id']
            return {'widgets': values, 'widget': next((w for w in values if w['id'] == widget_id), None), 'displays': monitors, 'error': self.load_error}

    def start(self):
        with self.lock:
            if self.started:
                return
            self.started = True
        if sys.platform == 'win32':
            try:
                from Microsoft.Win32 import SystemEvents
                self._display_handler = lambda *_: self._display_changed()
                SystemEvents.DisplaySettingsChanged += self._display_handler
                self._session_ending_handler = lambda *_: self._handle_system_shutdown()
                SystemEvents.SessionEnding += self._session_ending_handler
            except Exception as error:
                self.log(f'Віджети: події екранів, {type(error).__name__}')
        for widget in list(self.widgets):
            if widget['visible']:
                self._show(widget)

    def begin_system_shutdown(self):
        """Фіксує завершення роботи ОС/програми, щоб закриття вікон не вимикало віджети в конфігу."""
        with self.lock:
            self.stopping = True
            for timer in self.timers.values():
                timer.cancel()
            self.timers.clear()
            if self.display_timer:
                self.display_timer.cancel()
                self.display_timer = None

    def _handle_system_shutdown(self):
        self.begin_system_shutdown()
        callback = self.on_system_shutdown
        if callback:
            try:
                callback()
            except Exception as error:
                self.log(f'Віджети: завершення сесії, {type(error).__name__}')

    def create(self, kind):
        with self.lock:
            if kind not in KINDS:
                raise ValueError('Невідомий тип віджета')
            if len(self.widgets) >= 8:
                raise ValueError('Можна створити до восьми віджетів')
            widget = {'id': uuid4().hex, 'kind': kind, 'visible': True, 'locked': False, 'on_top': False, 'opacity': 100, 'size': 'regular', 'position': None}
            self.widgets.append(widget)
            self._save()
        self._show(widget)
        return self.snapshot()

    def _show(self, widget):
        with self.lock:
            if self.stopping:
                return
            if widget['id'] in self.windows:
                return
            width, height = SIZES[widget['size']]
            window = self.create_window(f"{KINDS[widget['kind']]} · School Manager", f"{self.base_url}/widgets.html?id={widget['id']}",
                width=width, height=height, min_size=(280, 300), frameless=True, easy_drag=False, resizable=False,
                hidden=True, transparent=sys.platform == 'win32', background_color='#111827',
                on_top=widget['on_top'], js_api=WidgetApi(self, widget['id']))
            self.windows[widget['id']] = window
            window.events.loaded += lambda: self._ready(widget['id'])
            window.events.moved += lambda *args: self._moved(widget['id'])
            window.events.resized += lambda *args: self._moved(widget['id'])
            window.events.closed += lambda: self._closed(widget['id'], window)

    def _form(self, window):
        from webview.platforms.winforms import BrowserView
        return BrowserView.instances[window.uid]

    def _native(self, window, action):
        if sys.platform != 'win32':
            return
        from System import Action
        form = self._form(window)
        form.Invoke(Action(lambda: action(form)))

    def _prepare_native(self, widget_id, window):
        def prepare(form):
            current = self._native_forms.get(widget_id)
            if not current or current[0] is not window:
                if current:
                    current[1].HandleCreated -= current[2]
                    if len(current) > 3 and current[3] is not None and hasattr(current[1], 'FormClosing'):
                        current[1].FormClosing -= current[3]
                def refresh_style(sender):
                    try:
                        if not sender.IsDisposed and sender.IsHandleCreated:
                            _set_widget_window_style(sender)
                            _extend_widget_frame(sender)
                    except Exception as error:
                        self.log(f'Віджети: стиль вікна, {type(error).__name__}')
                def handle_created(sender, _args):
                    refresh_style(sender)
                    # Form.CreateHandle can overwrite ExStyle after HandleCreated is raised.
                    from System import Action
                    sender.BeginInvoke(Action(lambda: refresh_style(sender)))
                def handle_closing(_sender, args):
                    # При вимкненні Windows або закритті процесу не перетираємо visible=False
                    reason = str(getattr(args, 'CloseReason', ''))
                    if reason in {'WindowsShutDown', 'ApplicationExitCall', 'TaskManagerClosing'}:
                        self._handle_system_shutdown()
                form.HandleCreated += handle_created
                closing_handler = None
                if hasattr(form, 'FormClosing'):
                    form.FormClosing += handle_closing
                    closing_handler = handle_closing
                self._native_forms[widget_id] = (window, form, handle_created, closing_handler)
            # WinForms can recreate the HWND here; subscribe before changing the property.
            form.ShowInTaskbar = False
            _set_widget_window_style(form)
            try:
                _extend_widget_frame(form)
            except (OSError, RuntimeError) as error:
                self.log(f'Віджети: прозорість фону, {type(error).__name__}')
        self._native(window, prepare)

    def _bounds(self, window):
        if sys.platform == 'win32':
            user = ctypes.WinDLL('user32')
            user.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
            rect = wintypes.RECT()
            if user.GetWindowRect(int(self._form(window).Handle.ToInt64()), ctypes.byref(rect)):
                return {'x': rect.left, 'y': rect.top, 'width': rect.right - rect.left, 'height': rect.bottom - rect.top}
        return {key: int(getattr(window, key)) for key in ('x', 'y', 'width', 'height')}

    def _place(self, widget_id):
        with self.lock:
            window = self.windows.get(widget_id)
            if self.stopping or not window or not window.events.shown.is_set():
                return
            monitors = displays()
            if not monitors:
                return
            widget = self._find(widget_id)
            bounds = resolve_position(widget, monitors, self.widgets.index(widget))
            self.applied[widget_id] = bounds
        if sys.platform == 'win32':
            def apply(form):
                user = ctypes.WinDLL('user32')
                user.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT]
                user.SetWindowPos(int(form.Handle.ToInt64()), None, bounds['x'], bounds['y'], bounds['width'], bounds['height'], 0x14)
                form.TopMost = widget['on_top']
                _set_widget_window_style(form)
                gdi = ctypes.WinDLL('gdi32')
                gdi.CreateRoundRectRgn.argtypes = [ctypes.c_int] * 6
                gdi.CreateRoundRectRgn.restype = wintypes.HANDLE
                user.SetWindowRgn.argtypes = [wintypes.HWND, wintypes.HANDLE, wintypes.BOOL]
                radius = round(28 * float(form.DeviceDpi) / 96)
                region = gdi.CreateRoundRectRgn(0, 0, bounds['width'] + 1, bounds['height'] + 1, radius, radius)
                if not user.SetWindowRgn(int(form.Handle.ToInt64()), region, True):
                    gdi.DeleteObject.argtypes = [wintypes.HANDLE]
                    gdi.DeleteObject(region)
            self._native(window, apply)
        else:
            window.move(bounds['x'], bounds['y']); window.resize(bounds['width'], bounds['height'])
            window.on_top = widget['on_top']

    def _ready(self, widget_id):
        try:
            with self.lock:
                window = self.windows.get(widget_id)
                if not window or self.stopping:
                    return
                # Serialize initial positioning with hide/close requests.
                self._prepare_native(widget_id, window)
                self._place(widget_id)
                window.show()
                self._place(widget_id)
                widget = self._find(widget_id)
                monitors = displays()
                if not widget.get('position') and monitors:
                    widget['position'] = remember_position(self._bounds(window), monitors)
                    store_display_position(widget, widget['position'])
                    self._save()
        except Exception as error:
            self.log(f'Віджети: відкриття, {type(error).__name__}')

    def _moved(self, widget_id):
        with self.lock:
            window = self.windows.get(widget_id)
            if self.stopping or not window or widget_id not in self.applied:
                return
            # Не робимо WinAPI GetWindowRect під час перетягування незакріпленого віджета
            if not self._find(widget_id)['locked']:
                return
            if self._bounds(window) == self.applied[widget_id]:
                return
            timer = self.timers.pop(widget_id, None)
            if timer:
                timer.cancel()
            timer = threading.Timer(.35, self._restore_locked, args=(widget_id, window))
            timer.daemon = True
            self.timers[widget_id] = timer
            timer.start()

    def _restore_locked(self, widget_id, window):
        try:
            with self.lock:
                if self.stopping or self.windows.get(widget_id) is not window:
                    return
                self.timers.pop(widget_id, None)
                if not self._find(widget_id)['locked']:
                    return
            self._place(widget_id)
        except Exception as error:
            self.log(f'Віджети: відновлення позиції, {type(error).__name__}')

    def update(self, widget_id, changes):
        with self.lock:
            widget = self._find(widget_id)
            window = self.windows.get(widget_id)
            updated = validate_change(widget, changes)
            if 'display_id' in changes:
                monitor = find_display(displays(), changes['display_id'])
                if monitor is None:
                    raise ValueError('Цей екран зараз не підключений')
                saved_for_monitor = get_display_position(updated, monitor)
                if saved_for_monitor:
                    updated['position'] = {**saved_for_monitor, 'display_id': monitor['id']}
                else:
                    updated['position']['display_id'] = monitor['id']
                store_display_position(updated, updated['position'])
            self.widgets[self.widgets.index(widget)] = updated
            self._save()
        if not updated['visible'] and window:
            with self.lock:
                self.windows.pop(widget_id, None)
                self.applied.pop(widget_id, None)
                timer = self.timers.pop(widget_id, None)
                if timer:
                    timer.cancel()
            window.destroy()
        elif updated['visible'] and not window:
            self._show(updated)
        elif window:
            self._place(widget_id)
            window.evaluate_js("window.dispatchEvent(new Event('widget-settings-changed'))")
        return self.snapshot(widget_id)

    def remove(self, widget_id):
        with self.lock:
            widget = self._find(widget_id)
            self.widgets.remove(widget)
            self._save()
            window = self.windows.pop(widget_id, None)
            self.applied.pop(widget_id, None)
            timer = self.timers.pop(widget_id, None)
            if timer:
                timer.cancel()
        if window:
            window.destroy()
        return self.snapshot()

    def _closed(self, widget_id, window):
        with self.lock:
            native = self._native_forms.get(widget_id)
            if native and native[0] is window:
                self._native_forms.pop(widget_id)
                native[1].HandleCreated -= native[2]
                if len(native) > 3 and native[3] is not None and hasattr(native[1], 'FormClosing'):
                    native[1].FormClosing -= native[3]
            registered = self.windows.get(widget_id) is window
            if registered:
                self.windows.pop(widget_id, None)
                timer = self.timers.pop(widget_id, None)
                if timer:
                    timer.cancel()
                self.applied.pop(widget_id, None)
            widget = next((w for w in self.widgets if w['id'] == widget_id), None)
            if registered and widget and not self.stopping and widget['visible']:
                widget['visible'] = False
                self._save()

    def begin_drag(self, widget_id):
        with self.lock:
            widget = self._find(widget_id)
            window = self.windows.get(widget_id)
            if self.stopping or widget['locked'] or not window or sys.platform != 'win32':
                return False
            initial_bounds = self._bounds(window)
            initial_displays = displays()
            initial_position = widget['position']
            initial_display_timer = self.display_timer
        self._drag_native(window)
        with self.lock:
            if self.stopping or self.windows.get(widget_id) is not window:
                return True
            widget = self._find(widget_id)
            monitors = displays()
            if monitors != initial_displays or self.display_timer is not initial_display_timer:
                self._display_changed()
            elif not widget['locked'] and widget['position'] == initial_position and monitors:
                # Windows also moves windows during display changes. Save only a completed user drag.
                bounds = self._bounds(window)
                if bounds != initial_bounds:
                    moved_pos = remember_position(bounds, monitors)
                    widget['position'] = moved_pos
                    store_display_position(widget, moved_pos)
                    self.applied[widget_id] = bounds
                    self._save()
        return True

    def _drag_native(self, window):
        user = ctypes.WinDLL('user32')
        user.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        user.SendMessageW.restype = ctypes.c_ssize_t

        def drag(form):
            user.ReleaseCapture()
            user.SendMessageW(int(form.Handle.ToInt64()), 0xA1, 2, 0)

        self._native(window, drag)

    def resize(self, widget_id, width, height):
        with self.lock:
            widget = self._find(widget_id)
            if widget['locked']:
                return False
            if type(width) not in (int, float) or type(height) not in (int, float) or not 280 <= width <= 1000 or not 300 <= height <= 1200:
                raise ValueError('Некоректний розмір')
            monitors = displays()
            if not monitors:
                return False
            bounds = self._bounds(self.windows[widget_id])
            screen = choose_display(bounds, monitors)
            desired = {**bounds, 'width': round(width * screen.get('scale', 1)), 'height': round(height * screen.get('scale', 1))}
            resized_pos = remember_resized_position(widget, desired, monitors)
            widget['position'] = resized_pos
            store_display_position(widget, remember_position(desired, monitors))
            self._save()
        self._place(widget_id)
        return True

    def resize_delta(self, widget_id, delta_x, delta_y, pixel_ratio):
        import math
        if any(type(value) not in (int, float) or not math.isfinite(value) for value in (delta_x, delta_y, pixel_ratio)) or not .5 <= pixel_ratio <= 4 or abs(delta_x) > 5000 or abs(delta_y) > 5000:
            raise ValueError('Некоректна зміна розміру')
        with self.lock:
            widget = self._find(widget_id)
            if widget['locked'] or max(abs(delta_x), abs(delta_y)) < 1:
                return False
            monitors = displays()
            if not monitors:
                return False
            bounds = self._bounds(self.windows[widget_id])
            screen = choose_display(bounds, monitors)
            scale, work = screen.get('scale', 1), screen['work']
            for key, delta, minimum, maximum in (('width', delta_x, 280, 1000), ('height', delta_y, 300, 1200)):
                lower = min(work[key], max(200 * scale, minimum * pixel_ratio))
                upper = min(work[key], 1600 * scale, maximum * pixel_ratio)
                bounds[key] = round(max(lower, min(upper, bounds[key] + delta * pixel_ratio)))
            resized_pos = remember_resized_position(widget, bounds, monitors)
            widget['position'] = resized_pos
            store_display_position(widget, remember_position(bounds, monitors))
            self._save()
        self._place(widget_id)
        return True

    def _display_changed(self):
        with self.lock:
            if self.stopping:
                return
            if self.display_timer:
                self.display_timer.cancel()
            for timer in self.timers.values():
                timer.cancel()
            self.timers.clear()
            self.display_timer = threading.Timer(.7, self._restore_positions)
            self.display_timer.daemon = True
            self.display_timer.start()

    def _restore_positions(self):
        with self.lock:
            if self.stopping:
                return
            widget_ids = list(self.windows)
        for widget_id in widget_ids:
            try:
                self._place(widget_id)
            except Exception as error:
                self.log(f'Віджети: зміна екрана, {type(error).__name__}')

    def shutdown(self):
        with self.lock:
            self.stopping = True
            for timer in self.timers.values():
                timer.cancel()
            self.timers.clear()
            if self.display_timer:
                self.display_timer.cancel()
                self.display_timer = None
            windows = list(self.windows.values())
            self.windows.clear()
        if self._display_handler or self._session_ending_handler:
            try:
                from Microsoft.Win32 import SystemEvents
                if self._display_handler:
                    SystemEvents.DisplaySettingsChanged -= self._display_handler
                    self._display_handler = None
                if self._session_ending_handler:
                    SystemEvents.SessionEnding -= self._session_ending_handler
                    self._session_ending_handler = None
            except Exception:
                self._display_handler = None
                self._session_ending_handler = None
        for window in windows:
            try:
                window.destroy()
            except Exception:
                pass
