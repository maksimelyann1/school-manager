// Палітра кольорів подій та задач (сумісна з Google Calendar)
export const PLANNER_COLORS = [
    ['Лавандовий', '#a4bdfc'], ['Шавлія', '#7ae7bf'], ['Виноградний', '#dbadff'],
    ['Фламінго', '#ff887c'], ['Банановий', '#fbd75b'], ['Мандариновий', '#ffb878'],
    ['Бірюзовий', '#46d6db'], ['Графітовий', '#e1e1e1'], ['Чорничний', '#5484ed'],
    ['Базиліковий', '#51b749'], ['Томатний', '#dc2127'],
]

export function writablePlannerCalendars(google) {
    return (google?.calendars || []).filter(calendar => calendar.visible && calendar.writable &&
        (!calendar.connection_state || ['connected', 'error'].includes(calendar.connection_state)))
}

export function plannerGoogleDefaults(form, current, google, syncPreference) {
    if (current.id || !form.date || (form.google_enabled ? form.google_calendar_id : syncPreference === false) ||
        !(google?.connections || [google?.connection]).some(connection => ['connected', 'error'].includes(connection?.state))) return form
    const calendars = writablePlannerCalendars(google)
    const calendar = calendars.find(calendar => calendar.id === form.google_calendar_id) ||
        calendars.find(calendar => calendar.managed) || calendars[0]
    return calendar ? { ...form, google_enabled: true, google_calendar_id: calendar.id } : form
}

export function plannerReminderDefaults(form, settings, current = form) {
    const defaults = { system: form.kind === 'event', telegram: false, minutes_before: 0, all_day_time: '09:00', ...(settings?.defaults || {}) }
    if (form.kind !== 'event') return { ...defaults, system: false, telegram: false }
    const calendar = (form.google_enabled || form.source === 'google') && settings?.calendars?.find(value => value.calendar_id === Number(form.google_calendar_id))
    const chosen = { ...defaults, ...calendar?.preferences }
    return { ...chosen, telegram: !current.id && form.source !== 'google' && !!chosen.telegram }
}

export function plannerReminderPayload(current, defaults, override, dirty) {
    if (!current.id && (override?.telegram ?? defaults.telegram)) return { ...override, telegram: true }
    return dirty ? override : undefined
}

// Keep legacy metadata on existing records; the editor only changes calendar fields.
export function plannerEditorValues(form, current, attendees) {
    const keys = ['title', 'description', 'location', 'recurrence', 'attendees', 'meet_requested',
        'kind', 'date', 'time', 'end_date', 'end_time', 'timezone', 'fold', 'parent_id',
        'google_enabled', 'google_calendar_id', 'color']
    const values = Object.fromEntries(keys.filter(key => form[key] !== undefined).map(key => [
        key, form[key] === '' && !['title', 'description', 'location'].includes(key) ? null : form[key],
    ]))
    values.fold = form.fold ?? 0
    if (!current.id) values.category = form.kind === 'event' ? 'event' : 'other'
    if (form.kind === 'event') {
        values.attendees = attendees
        if (current.status === 'done') values.status = 'open'
    }
    if (!values.date) Object.assign(values, { time: null, end_date: null, end_time: null })
    if (!values.time) values.end_time = null
    return values
}
