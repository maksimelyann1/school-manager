"""Persistent widget placement independent of Windows and GUI threads."""
from copy import deepcopy

KINDS = {'calendar': 'Календар', 'agenda': 'Мої справи', 'lessons': 'Найближчі уроки', 'reports': 'Звіти батькам'}
SIZES = {'compact': (340, 430), 'regular': (380, 520), 'large': (440, 620)}


def find_display(displays, display_id):
    if not isinstance(display_id, str):
        return None
    matching_id = display_id.casefold()
    return (next((display for display in displays if display['id'].casefold() == matching_id), None)
            or next((display for display in displays if display.get('device', '').casefold() == matching_id), None))


def choose_display(bounds, displays):
    def intersection(display):
        area = display['work']
        return max(0, min(bounds['x'] + bounds['width'], area['x'] + area['width']) - max(bounds['x'], area['x'])) * max(0, min(bounds['y'] + bounds['height'], area['y'] + area['height']) - max(bounds['y'], area['y']))
    return max(displays, key=intersection)


def remember_position(bounds, displays):
    display = choose_display(bounds, displays)
    area = display['work']
    scale = display.get('scale', 1)
    return {'display_id': display['id'], 'width': round(bounds['width'] / scale), 'height': round(bounds['height'] / scale),
            'u': max(0, min(1, (bounds['x'] - area['x']) / max(1, area['width'] - bounds['width']))),
            'v': max(0, min(1, (bounds['y'] - area['y']) / max(1, area['height'] - bounds['height'])))}


def remember_resized_position(widget, bounds, displays):
    position = remember_position(bounds, displays)
    preferred = widget.get('position')
    if preferred and find_display(displays, preferred['display_id']) is None:
        return {**preferred, 'width': position['width'], 'height': position['height']}
    return position


def is_valid_position(position):
    if not isinstance(position, dict):
        return False
    return (
        isinstance(position.get('display_id'), str)
        and all(type(position.get(k)) in (int, float) and 0 <= position[k] <= 1 for k in ('u', 'v'))
        and all(type(position.get(k)) is int and 200 <= position[k] <= 1600 for k in ('width', 'height'))
    )


def _display_keys(display):
    if isinstance(display, str):
        return {display.casefold()}
    keys = {str(display.get('id', '')).casefold()}
    device = str(display.get('device', '') or '').casefold()
    if device:
        keys.add(device)
    return {k for k in keys if k}


def get_display_position(widget, display):
    """Повертає збережені координати віджета саме для конкретного екрана, якщо вони є."""
    by_display = widget.get('positions_by_display')
    if not isinstance(by_display, dict) or not display:
        return None
    keys = _display_keys(display)
    for key, pos in by_display.items():
        if isinstance(key, str) and key.casefold() in keys and is_valid_position(pos):
            return dict(pos)
    return None


def store_display_position(widget, position):
    """Зберігає координати віджета у словнику позицій по екранах (без втрати інших моніторів)."""
    if not is_valid_position(position):
        return
    by_display = widget.get('positions_by_display')
    if not isinstance(by_display, dict):
        by_display = {}
        widget['positions_by_display'] = by_display
    target_key = position['display_id']
    target_fold = target_key.casefold()
    for existing_key in list(by_display):
        if isinstance(existing_key, str) and existing_key.casefold() == target_fold and existing_key != target_key:
            by_display.pop(existing_key, None)
    by_display[target_key] = dict(position)


def resolve_position(widget, displays, index=0):
    preferred = widget.get('position') or {}
    display = find_display(displays, preferred.get('display_id'))
    display = display or next((d for d in displays if d.get('primary')), displays[0])
    # Якщо для цього екрана вже збережені власні координати — використовуємо саме їх
    saved = get_display_position(widget, display)
    source = saved or preferred
    area = display['work']
    scale = display.get('scale', 1)
    defaults = SIZES[widget['size']]
    width = min(area['width'], round(source.get('width', defaults[0]) * scale))
    height = min(area['height'], round(source.get('height', defaults[1]) * scale))
    u, v = source.get('u', 1), source.get('v', min(.8, .08 + .12 * index))
    return {'x': round(area['x'] + max(0, area['width'] - width) * u),
            'y': round(area['y'] + max(0, area['height'] - height) * v), 'width': width, 'height': height}


def validate_change(widget, changes):
    if not isinstance(changes, dict) or set(changes) - {'visible', 'locked', 'on_top', 'opacity', 'size', 'display_id'}:
        raise ValueError('Невідоме налаштування віджета')
    result = deepcopy(widget)
    for key in ('visible', 'locked', 'on_top'):
        if key in changes:
            if type(changes[key]) is not bool:
                raise ValueError('Некоректний перемикач віджета')
            result[key] = changes[key]
    if 'opacity' in changes:
        value = changes['opacity']
        if type(value) is not int or not 35 <= value <= 100:
            raise ValueError('Непрозорість має бути від 35 до 100%')
        result['opacity'] = value
    if 'size' in changes:
        if changes['size'] not in SIZES:
            raise ValueError('Невідомий розмір віджета')
        result['size'] = changes['size']
        if result.get('position') and changes['size'] != widget['size']:
            result['position']['width'], result['position']['height'] = SIZES[changes['size']]
            store_display_position(result, result['position'])
    if 'display_id' in changes:
        if not isinstance(changes['display_id'], str):
            raise ValueError('Невідомий екран')
        # Спершу зберігаємо позицію попереднього екрана
        if is_valid_position(result.get('position')):
            store_display_position(result, result['position'])
        target_id = changes['display_id']
        saved = get_display_position(result, target_id)
        if saved:
            result['position'] = {**saved, 'display_id': target_id}
        else:
            width, height = SIZES[result['size']]
            result['position'] = {**(result.get('position') or {'u': 1, 'v': .08, 'width': width, 'height': height}), 'display_id': target_id}
        store_display_position(result, result['position'])
    return result
