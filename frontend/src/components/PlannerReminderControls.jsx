import { DateTime } from 'luxon'
import { AppSelect } from './FormControls'

export const reminderLeadOptions = [0, 5, 10, 15, 30, 60, 120, 1440, 2880, 10080].map(value => ({
    value,
    label: value === 0 ? 'На початку події' : value >= 1440 ? `За ${value / 1440} дн.` : value >= 60 ? `За ${value / 60} год.` : `За ${value} хв.`,
}))

export function ReminderChoices({ value, onChange, disabled, telegramLabel = 'Telegram — Збережене', selectProps = {} }) {
    const options = reminderLeadOptions.some(option => option.value === value.minutes_before)
        ? reminderLeadOptions : [...reminderLeadOptions, { value: value.minutes_before, label: `За ${value.minutes_before} хв.` }]
    return <div className="planner-reminder-choices">
        <div className="planner-reminder-channels">
            <label className="planner-check"><input type="checkbox" checked={!!value.system} disabled={disabled} onChange={event => onChange({ ...value, system: event.target.checked }, 'system')} />На комп’ютері</label>
            <label className="planner-check"><input type="checkbox" checked={!!value.telegram} disabled={disabled} onChange={event => onChange({ ...value, telegram: event.target.checked }, 'telegram')} />{telegramLabel}</label>
        </div>
        <div className="planner-reminder-lead"><span>Коли нагадати</span><AppSelect {...selectProps} disabled={disabled || (!value.system && !value.telegram)} ariaLabel="Коли нагадати" value={value.minutes_before} onChange={minutes => onChange({ ...value, minutes_before: Number(minutes) }, 'minutes_before')} options={options} /></div>
    </div>
}

export default function PlannerReminderControls({ form, value, allDayTime = '09:00', inherited, disabled, onChange, onReset, selectProps }) {
    const start = form.date ? DateTime.fromISO(`${form.date}T${form.time || allDayTime}`, { zone: form.timezone }) : null
    const offsets = start?.getPossibleOffsets().sort((first, second) => first.toMillis() - second.toMillis())
    const at = (offsets?.[form.fold || 0] || start)?.minus({ minutes: value.minutes_before })
    return <section className="planner-reminders planner-reminders--automatic" aria-labelledby="planner-reminder-title">
        <div className="planner-reminders__heading"><h3 id="planner-reminder-title">Нагадування</h3><span>{inherited ? 'Типові для календаря' : 'Для цієї події'}</span></div>
        <ReminderChoices value={value} onChange={onChange} disabled={disabled} selectProps={selectProps} />
        <p className="planner-reminders__time" aria-live="polite">{!form.date ? 'Оберіть дату події.' : value.system || value.telegram ? `${at?.isValid ? at.setLocale('uk').toFormat('d MMMM · HH:mm') : 'Перевірте дату й час'}${!form.time ? ' · подія на весь день' : ''}` : 'Нагадування вимкнено для цієї події.'}</p>
        <div className="planner-reminders__footnote"><small>Час змінюється разом із подією. На ПК — поки School Manager запущений.</small>{!inherited && <button type="button" disabled={disabled} onClick={onReset}>Типові налаштування</button>}</div>
    </section>
}
