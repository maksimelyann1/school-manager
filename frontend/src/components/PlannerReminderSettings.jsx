import { useEffect, useState } from 'react'
import { api } from '../api/client'
import { ReminderChoices } from './PlannerReminderControls'

const telegramPresetLabel = 'Позначати Telegram у нових подіях'

export default function PlannerReminderSettings({ onChanged, onSettings, calendars, initialSettings = null, embedded = false }) {
    const [settings, setSettings] = useState(initialSettings)
    const [busy, setBusy] = useState(false)
    const [error, setError] = useState('')
    const [saved, setSaved] = useState(false)
    useEffect(() => {
        if (initialSettings && !settings) {
            setSettings(initialSettings)
        }
    }, [initialSettings])
    useEffect(() => {
        if (initialSettings) return undefined
        const controller = new AbortController()
        api.get('/planner/reminder-settings', { signal: controller.signal })
            .then(data => { setSettings(data); onSettings?.(data) })
            .catch(err => { if (err.name !== 'AbortError') setError('Не вдалося завантажити налаштування нагадувань.') })
        return () => controller.abort()
    }, [initialSettings, onSettings])
    const change = value => { setSettings(value); setSaved(false) }
    const calendarValue = id => settings.calendars?.find(calendar => calendar.calendar_id === id)?.preferences
    const changeCalendar = (id, preferences) => change({ ...settings, calendars: [
        ...(settings.calendars || []).filter(calendar => calendar.calendar_id !== id), { calendar_id: id, preferences },
    ] })
    const save = async () => {
        setBusy(true); setError(''); setSaved(false)
        try {
            const updated = await api.put('/planner/reminder-settings', settings)
            setSettings(updated)
            onSettings?.(updated)
            setSaved(true)
            onChanged()
        }
        catch (err) { setError(typeof err.data?.detail === 'string' ? err.data.detail : 'Не вдалося зберегти налаштування.') }
        finally { setBusy(false) }
    }
    return <details className="planner-google planner-reminder-settings" open={embedded || undefined}><summary>Нагадування · налаштування календарів</summary>
        {error && <p className="planner-error" role="alert">{error}</p>}
        {!settings && !error && <p>Завантаження…</p>}
        {settings && <>
            <p>Типові сповіщення на ПК діють для нових і наявних подій, зокрема з прихованих Google Календарів.</p>
            <ReminderChoices value={settings.defaults} disabled={busy} telegramLabel={telegramPresetLabel} onChange={defaults => change({ ...settings, defaults })} />
            <label className="planner-all-day-reminder">Для подій на весь день<input aria-label="Час нагадування про події на весь день" type="time" value={settings.defaults.all_day_time || '09:00'} disabled={busy} onChange={event => change({ ...settings, defaults: { ...settings.defaults, all_day_time: event.target.value } })} /></label>
            <p>Сповіщення на ПК працюють, поки School Manager запущений. Параметр Telegram лише ставить галочку у формі нової події. Нагадування у «Збережене» планується після її збереження з галочкою.</p>
            {!!calendars.length && <div className="planner-reminder-calendars">{calendars.map(calendar => {
                const preferences = calendarValue(calendar.id)
                return <div className="planner-reminder-calendar" key={calendar.id}>
                    <div><strong>{calendar.name}</strong><small>{calendar.account_email}{!calendar.visible ? ' · прихований у задачнику' : ''}</small></div>
                    <label className="planner-check"><input type="checkbox" checked={!preferences} disabled={busy} onChange={event => changeCalendar(calendar.id, event.target.checked ? null : { ...settings.defaults })} />Як у типових налаштуваннях</label>
                    {preferences && <><ReminderChoices value={preferences} disabled={busy} telegramLabel={telegramPresetLabel} onChange={value => changeCalendar(calendar.id, value)} /><label className="planner-all-day-reminder">Для подій на весь день<input aria-label={`Час нагадування на весь день — ${calendar.name}`} type="time" value={preferences.all_day_time || settings.defaults.all_day_time || '09:00'} disabled={busy} onChange={event => changeCalendar(calendar.id, { ...preferences, all_day_time: event.target.value })} /></label></>}
                </div>
            })}</div>}
            <div className="planner-actions"><button type="button" className="btn btn-primary" disabled={busy} onClick={save}>{busy ? 'Збереження…' : 'Зберегти налаштування'}</button>{saved && <span role="status">Збережено</span>}</div>
        </>}
    </details>
}
