import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { DateTime } from 'luxon'
import { IconLock, IconLockOpen, IconX, IconPlus, IconExternalLink, IconChevronLeft, IconChevronRight, IconRefresh, IconPin, IconGripVertical, IconBell, IconArrowDownRight } from '@tabler/icons-react'
import { api } from '../api/client'
import { PLANNER_COLORS } from '../utils/plannerValues'
import { announceChange, desktopCall, widgetChannel, widgetKinds } from './bridge'

const TZ = 'Europe/Kyiv'
const AUTO_REFRESH_MS = 180_000
const FOCUS_THROTTLE_MS = 15_000
const now = () => DateTime.now().setZone(TZ)
const day = () => now().toISODate()
const labels = ['Пн', 'Вт', 'Ср', 'Чт', 'Пт', 'Сб', 'Нд']

const itemOnDay = (item, date) => {
    const start = item.time ? DateTime.fromISO(item.start).setZone(TZ).toISODate() : item.date
    const end = item.time ? DateTime.fromISO(item.end || item.start).setZone(TZ).minus({ milliseconds: 1 }).toISODate() : item.end_date || item.date
    return start && start <= date && end >= date
}

// Підбирає найближчий майбутній час, якщо подія створюється на сьогодні
const defaultTimeForDate = date => {
    const current = now()
    if (date !== current.toISODate()) return '09:00'
    const nextHour = current.plus({ hours: 1 }).startOf('hour')
    if (nextHour.toISODate() !== date) return '23:00'
    return nextHour.toFormat('HH:mm')
}

// Контрастний колір галочки на кружечку палітри
const swatchCheckColor = hex => {
    if (!hex || hex.length < 7) return '#ffffff'
    const r = parseInt(hex.slice(1, 3), 16)
    const g = parseInt(hex.slice(3, 5), 16)
    const b = parseInt(hex.slice(5, 7), 16)
    return (r * 299 + g * 587 + b * 114) / 1000 >= 150 ? '#0f172a' : '#ffffff'
}

// Короткий зворотний відлік до початку уроку
const formatLessonCountdown = (startDt, currentNow) => {
    const diffMin = Math.ceil(startDt.diff(currentNow, 'minutes').minutes)
    if (diffMin <= 0) return ''
    if (diffMin < 60) return `через ${diffMin} хв`
    const hours = Math.floor(diffMin / 60)
    const mins = diffMin % 60
    return mins ? `через ${hours} год ${mins} хв` : `через ${hours} год`
}

// Форматує дату та проміжок часу для події/задачі у віджеті
const formatItemSchedule = (item, kind) => {
    if (item.start && !item.all_day) {
        const start = DateTime.fromISO(item.start).setZone(TZ)
        const end = item.end ? DateTime.fromISO(item.end).setZone(TZ) : null
        const sameDay = end && end.toISODate() === start.toISODate()
        const timeRange = end && sameDay && end > start
            ? `${start.toFormat('HH:mm')}–${end.toFormat('HH:mm')}`
            : start.toFormat('HH:mm')
        if (kind === 'calendar') return timeRange
        return `${start.toFormat('dd.LL')} · ${timeRange}`
    }
    if (item.date) {
        if (kind === 'calendar') return 'Увесь день'
        return `${DateTime.fromISO(item.date).toFormat('dd.LL')} · Увесь день`
    }
    return 'Без дати'
}

function ReportsContent({ rows, summary, loading, openReport }) {
    return <>
        <div className="widget-report-summary">
            <strong>Потребують звіту{summary && ` · ${summary.count}`}</strong>
            {summary && <small>Автовідправка {summary.auto_enabled ? 'увімкнена' : 'вимкнена'}</small>}
        </div>
        <div className="widget-items" aria-busy={loading}>
            {rows.map(item => {
                const isSending = item.delivery_status === 'sending'
                const needsAttention = Boolean(
                    (item.delivery_status && !isSending)
                    || item.manual_required
                    || !item.mapping_ready
                )
                const action = isSending ? 'Триває відправка' :
                    item.delivery_status ? 'Перевірити доставку' :
                    item.manual_required ? 'Потрібне ручне рішення' :
                    !item.mapping_ready ? 'Не вибрано Telegram-чат' : 'Очікує відправки'
                const actionClass = isSending
                    ? 'widget-report-action widget-report-action--info'
                    : needsAttention
                        ? 'widget-report-action widget-report-action--warn'
                        : 'widget-report-action'
                return <div className={`widget-item ${needsAttention ? 'widget-item--warn' : ''}`} key={`${item.id}:${item.date}`}>
                    <button className="widget-item-body" onClick={() => openReport(item)}>
                        <strong>{item.title}</strong>
                        <small>{DateTime.fromISO(item.date).toFormat('dd.LL.yyyy')} · до {item.end_time}</small>
                        <small className={actionClass}>{action}</small>
                    </button>
                </div>
            })}
            {!rows.length && <p className="widget-empty">{loading ? 'Завантаження…' : summary && 'Немає уроків, що потребують звіту'}</p>}
            {summary?.count > rows.length && <p className="widget-empty">Повний список є в розділі «Звіти батькам».</p>}
        </div>
    </>
}

export default function WidgetSurface() {
    const [widget, setWidget] = useState(null)
    const [items, setItems] = useState([])
    const [reportSummary, setReportSummary] = useState(null)
    const [error, setError] = useState('')
    const [loading, setLoading] = useState(true)
    const [refreshing, setRefreshing] = useState(false)
    const [month, setMonth] = useState(() => now().startOf('month').toISODate())
    const [selected, setSelected] = useState(day)
    const [today, setToday] = useState(day)
    const [clock, setClock] = useState(() => now().toMillis())
    const [draft, setDraft] = useState(null)
    const [draftError, setDraftError] = useState('')
    const [saving, setSaving] = useState(false)
    const [google, setGoogle] = useState(null)
    const controller = useRef(null)
    const mounted = useRef(false)
    const busy = useRef(false)
    const requestGeneration = useRef(0)
    const lastLoadAt = useRef(0)
    const lastPayloadKey = useRef('')
    const loadRef = useRef(null)
    const resizeStart = useRef(null)
    const resizeOutput = useRef(null)
    const [resizeHint, setResizeHint] = useState(null)

    const first = DateTime.fromISO(month).startOf('week')
    const from = widget?.kind === 'calendar' ? first.toISODate() : today
    const until = widget?.kind === 'calendar' ? first.plus({ days: 42 }).toISODate() : DateTime.fromISO(today).plus({ days: 14 }).toISODate()

    const readSettings = useCallback(async () => {
        if (!window.pywebview?.api?.get_widget_state) return
        const data = await desktopCall('get_widget_state')
        if (mounted.current) { setWidget(data.widget); if (data.error) setError(data.error) }
    }, [])
    useEffect(() => {
        mounted.current = true
        const settings = () => readSettings().catch(() => { if (mounted.current) setError('Не вдалося прочитати налаштування віджета.') })
        settings()
        window.addEventListener('pywebviewready', settings)
        window.addEventListener('widget-settings-changed', settings)
        return () => { mounted.current = false; controller.current?.abort(); window.removeEventListener('pywebviewready', settings); window.removeEventListener('widget-settings-changed', settings) }
    }, [readSettings])

    const load = useCallback(async (manual = false) => {
        if (!widget) return
        controller.current?.abort()
        const current = new AbortController()
        controller.current = current
        const generation = ++requestGeneration.current
        if (manual) setRefreshing(true)
        try {
            const params = new URLSearchParams({ bucket: 'calendar', start: from, end: until, limit: 300, track_activity: false })
            const path = ['lessons', 'reports'].includes(widget.kind) ? `/widgets/${widget.kind}` : `/tasks?${params}`
            let entries
            let reportsMeta = null

            if (widget.kind === 'agenda') {
                // У «Моїх справах» показуємо прострочені + найближчі 14 днів + без дати без дублікатів
                const [upcomingRes, overdueRes, undatedRes] = await Promise.all([
                    api.get(path, { signal: current.signal }),
                    api.get('/tasks?bucket=overdue&limit=30&track_activity=false', { signal: current.signal }).catch(() => ({ items: [] })),
                    api.get('/tasks?bucket=undated&limit=30&track_activity=false', { signal: current.signal }),
                ])
                if (!Array.isArray(upcomingRes.items) || !Array.isArray(undatedRes.items)) {
                    throw new Error('Некоректний список справ')
                }
                const seen = new Set()
                entries = []
                for (const item of (overdueRes.items || [])) {
                    const key = item.occurrence_id || item.id
                    if (!seen.has(key)) { seen.add(key); entries.push({ ...item, _overdue: true }) }
                }
                for (const item of [...upcomingRes.items, ...undatedRes.items]) {
                    const key = item.occurrence_id || item.id
                    if (!seen.has(key)) { seen.add(key); entries.push(item) }
                }
            } else {
                const result = await api.get(path, { signal: current.signal })
                entries = result.items
                if (!Array.isArray(entries)) throw new Error('Некоректний список подій')
                if (widget.kind === 'reports') {
                    reportsMeta = { count: result.count, auto_enabled: result.auto_enabled }
                }
            }

            if (current.signal.aborted || !mounted.current || generation !== requestGeneration.current) return
            lastLoadAt.current = Date.now()
            const payloadKey = JSON.stringify({ entries, reportsMeta })
            if (payloadKey !== lastPayloadKey.current) {
                lastPayloadKey.current = payloadKey
                if (reportsMeta) setReportSummary(reportsMeta)
                setItems(entries)
            }
            setError(prev => (prev ? '' : prev))
        } catch (err) {
            if (err.name !== 'AbortError' && mounted.current) setError('Не вдалося оновити дані. Попередні записи збережено.')
        } finally {
            if (!current.signal.aborted && mounted.current) {
                setLoading(false)
                setRefreshing(false)
            }
        }
    }, [widget?.kind, from, until])

    loadRef.current = load

    // Первинне завантаження та перезавантаження при зміні типу віджета чи місяця
    useEffect(() => {
        load()
        return () => controller.current?.abort()
    }, [load])

    // Економне фонове автооновлення (раз на 3 хв) + миттєва реакція на BroadcastChannel і focus із throttle
    useEffect(() => {
        const refreshQuiet = () => {
            if (document.hidden) return
            const currentDay = day()
            setToday(prev => (prev === currentDay ? prev : currentDay))
            loadRef.current?.()
        }
        const onFocus = () => {
            if (document.hidden) return
            if (Date.now() - lastLoadAt.current < FOCUS_THROTTLE_MS) return
            refreshQuiet()
        }
        const timer = setInterval(refreshQuiet, AUTO_REFRESH_MS)
        window.addEventListener('focus', onFocus)
        const channel = window.BroadcastChannel ? new BroadcastChannel(widgetChannel) : null
        if (channel) channel.onmessage = refreshQuiet
        return () => {
            clearInterval(timer)
            window.removeEventListener('focus', onFocus)
            channel?.close()
        }
    }, [])

    // Локальний відлік часу щохвилини потрібен лише віджету «Найближчі уроки»
    useEffect(() => {
        if (widget?.kind !== 'lessons') return undefined
        const tick = () => {
            if (!document.hidden) setClock(now().toMillis())
        }
        const timer = setInterval(tick, 60_000)
        return () => clearInterval(timer)
    }, [widget?.kind])

    // Закриття форми швидкого створення клавішею Escape
    useEffect(() => {
        if (!draft) return undefined
        const onKeyDown = event => {
            if (event.key === 'Escape' && !saving) {
                event.preventDefault()
                setDraft(null)
                setDraftError('')
            }
        }
        window.addEventListener('keydown', onKeyDown)
        return () => window.removeEventListener('keydown', onKeyDown)
    }, [draft, saving])

    const changeSettings = async values => {
        try { const result = await desktopCall('update_widget', values); if (mounted.current) setWidget(result.widget); announceChange() }
        catch { setError('Не вдалося зберегти налаштування віджета.') }
    }

    const hideWidget = async () => {
        try {
            await desktopCall('hide_widget')
            announceChange()
        } catch {
            setError('Не вдалося приховати віджет.')
        }
    }

    // Одинарний клік по даті у календарі тільки вибирає день і показує його події
    const selectDate = dateKey => {
        setSelected(dateKey)
        const targetMonth = DateTime.fromISO(dateKey).startOf('month').toISODate()
        if (targetMonth && targetMonth !== month) setMonth(targetMonth)
    }

    const jumpToToday = () => {
        const currentDay = day()
        setToday(currentDay)
        setSelected(currentDay)
        setMonth(now().startOf('month').toISODate())
    }

    const closeDraft = () => {
        if (saving) return
        setDraft(null)
        setDraftError('')
    }

    const createDraft = date => {
        selectDate(date)
        setDraftError('')
        const isAgenda = widget?.kind === 'agenda'
        setDraft({
            title: '',
            date,
            time: defaultTimeForDate(date),
            all_day: isAgenda,
            kind: isAgenda ? 'task' : 'event',
            color: null,
            reminder: '0',
            google_enabled: false,
            google_calendar_id: '',
            request_id: crypto.randomUUID(),
        })
        api.get('/planner/google/status').then(data => { if (mounted.current) setGoogle(data) }).catch(() => { if (mounted.current) setGoogle(null) })
    }

    const create = async event => {
        event.preventDefault()
        if (busy.current) return
        const useTime = Boolean(draft.date) && !draft.all_day && Boolean(draft.time)
        const useReminder = useTime && draft.reminder !== '0'
        if (useReminder && DateTime.fromISO(`${draft.date}T${draft.time}`, { zone: TZ }).minus({ minutes: Number(draft.reminder) }) <= now()) {
            setDraftError('Нагадування має бути в майбутньому. Змініть дату або час.')
            return
        }
        busy.current = true; setSaving(true); setDraftError('')
        let savedItem = draft.savedItem
        try {
            const { title, date, time, kind, color, google_enabled, request_id, google_calendar_id } = draft
            const value = draft.savedItem || await api.post('/tasks', {
                title: title.trim(),
                date: date || null,
                time: useTime ? time : null,
                kind,
                category: kind === 'event' ? 'event' : 'other',
                color: color || null,
                google_enabled: Boolean(date) && google_enabled,
                request_id,
                google_calendar_id: Boolean(date) && google_enabled ? Number(google_calendar_id) : null,
            })
            savedItem = value
            if (useReminder) {
                setDraft(previous => previous ? { ...previous, savedItem: value } : previous)
                const at = DateTime.fromISO(`${date}T${time}`, { zone: TZ }).minus({ minutes: Number(draft.reminder) })
                await api.post(`/tasks/${value.id}/reminders`, { channel: 'system', date: at.toISODate(), time: at.toFormat('HH:mm'), revision: value.revision })
            }
            setDraft(null); setDraftError(''); announceChange(); await load()
        } catch (err) {
            setDraftError(savedItem ? 'Подію збережено, але нагадування не створено. Спробуйте ще раз.' : typeof err.data?.detail === 'string' ? err.data.detail : 'Не вдалося зберегти. Спробуйте ще раз.')
        } finally {
            busy.current = false
            if (mounted.current) setSaving(false)
        }
    }

    const complete = async item => {
        if (busy.current) return
        busy.current = true; setSaving(true)
        try { await api.patch(`/tasks/${item.id}`, { status: 'done', revision: item.revision }); announceChange(); await load() }
        catch (err) { setError(typeof err.data?.detail === 'string' ? err.data.detail : 'Не вдалося відмітити виконання.'); await load() }
        finally { busy.current = false; if (mounted.current) setSaving(false) }
    }

    const open = async item => {
        try { await desktopCall('open_widget_target', item?.date || selected, item?.id || null) }
        catch { setError('Не вдалося відкрити запис у програмі.') }
    }
    const openSchedule = async () => {
        try {
            if (window.pywebview?.api?.open_widget_schedule) {
                await desktopCall('open_widget_schedule')
            } else {
                await desktopCall('open_widget_report', null, null)
            }
        } catch {
            setError('Не вдалося відкрити розклад у програмі.')
        }
    }
    const openReport = async item => {
        try { await desktopCall('open_widget_report', item?.id ?? null, item?.date ?? null) }
        catch { setError('Не вдалося відкрити звіти в програмі.') }
    }
    const navigateMonth = offset => {
        const next = DateTime.fromISO(month).plus({ months: offset }).startOf('month')
        setMonth(next.toISODate())
        setSelected(next.set({ day: Math.min(DateTime.fromISO(selected).day, next.daysInMonth) }).toISODate())
    }

    useEffect(() => {
        const move = event => {
            if (!resizeStart.current) return
            const width = Math.max(280, Math.min(1000, Math.round(resizeStart.current.width + event.screenX - resizeStart.current.x)))
            const height = Math.max(300, Math.min(1200, Math.round(resizeStart.current.height + event.screenY - resizeStart.current.y)))
            if (resizeOutput.current) resizeOutput.current.textContent = `${width} × ${height}`
        }
        const finish = event => {
            const start = resizeStart.current
            if (!start) return
            resizeStart.current = null; setResizeHint(null)
            desktopCall('resize_widget', event.screenX - start.x, event.screenY - start.y, start.pixelRatio).catch(() => setError('Не вдалося змінити розмір.'))
        }
        const cancel = () => { resizeStart.current = null; setResizeHint(null) }
        window.addEventListener('pointermove', move); window.addEventListener('pointerup', finish)
        window.addEventListener('pointercancel', cancel); window.addEventListener('blur', cancel)
        return () => { window.removeEventListener('pointermove', move); window.removeEventListener('pointerup', finish); window.removeEventListener('pointercancel', cancel); window.removeEventListener('blur', cancel) }
    }, [])

    const calendarDays = useMemo(() => Array.from({ length: 42 }, (_, index) => first.plus({ days: index })), [month])
    // Обчислюємо кількість подій по днях один раз у useMemo замість 42×N парсингів дат на кожен рендер
    const dayCounts = useMemo(() => {
        if (widget?.kind !== 'calendar' || !items.length) return new Map()
        const counts = new Map()
        const rangeStart = calendarDays[0]?.toISODate()
        const rangeEnd = calendarDays[calendarDays.length - 1]?.toISODate()
        for (const item of items) {
            const start = item.time ? DateTime.fromISO(item.start).setZone(TZ).toISODate() : item.date
            const end = item.time ? DateTime.fromISO(item.end || item.start).setZone(TZ).minus({ milliseconds: 1 }).toISODate() : (item.end_date || item.date)
            if (!start || !end || end < rangeStart || start > rangeEnd) continue
            const clampedStart = start < rangeStart ? rangeStart : start
            const clampedEnd = end > rangeEnd ? rangeEnd : end
            let cursor = DateTime.fromISO(clampedStart)
            const stop = DateTime.fromISO(clampedEnd)
            while (cursor <= stop) {
                const key = cursor.toISODate()
                counts.set(key, (counts.get(key) || 0) + 1)
                cursor = cursor.plus({ days: 1 })
            }
        }
        return counts
    }, [widget?.kind, items, calendarDays])
    const rows = useMemo(
        () => (widget?.kind === 'calendar' ? items.filter(item => itemOnDay(item, selected)) : items),
        [widget?.kind, items, selected],
    )
    const overdueCount = widget?.kind === 'agenda' ? rows.filter(item => item._overdue).length : 0
    const calendars = (google?.calendars || []).filter(calendar => calendar.writable && calendar.visible)
    const currentNow = useMemo(() => DateTime.fromMillis(clock).setZone(TZ), [clock])
    const isNotTodayView = widget?.kind === 'calendar' && (selected !== today || month !== now().startOf('month').toISODate())

    if (!widget) return <div className="desktop-widget widget-fallback"><p role="status">{error || 'Завантаження віджета…'}</p></div>

    const footerAction = widget.kind === 'reports'
        ? { label: 'Відкрити звіти', onClick: () => openReport() }
        : widget.kind === 'lessons'
            ? { label: 'Відкрити розклад', onClick: openSchedule }
            : { label: 'Відкрити задачник', onClick: () => open() }

    return <article className={`desktop-widget desktop-widget--${widget.kind}`} style={{ '--widget-panel-opacity': (widget.opacity ?? 100) / 100 }}>
        <header className="widget-bar">
            <div className={`widget-drag ${widget.locked ? 'is-locked' : ''}`} onPointerDown={event => { if (!widget.locked && event.button === 0) { event.preventDefault(); desktopCall('begin_widget_drag').catch(() => setError('Не вдалося перемістити віджет.')) } }}><IconGripVertical size={15} /><strong>{widgetKinds[widget.kind]}</strong></div>
            <div className="widget-buttons">
                <button aria-label={widget.locked ? 'Розблокувати позицію' : 'Закріпити позицію'} title={widget.locked ? 'Розблокувати позицію' : 'Закріпити на цьому екрані'} className={widget.locked ? 'is-active' : ''} onClick={() => changeSettings({ locked: !widget.locked })}>{widget.locked ? <IconLock size={16} /> : <IconLockOpen size={16} />}</button>
                <button aria-label="Поверх інших вікон" title="Поверх інших вікон" aria-pressed={widget.on_top} className={widget.on_top ? 'is-active' : ''} onClick={() => changeSettings({ on_top: !widget.on_top })}><IconPin size={16} /></button>
                <button aria-label="Приховати віджет" title="Приховати" onClick={hideWidget}><IconX size={16} /></button>
            </div>
        </header>
        <div className="widget-content">
            {error && <div className="widget-error" role="alert"><span>{error}</span><button title="Повторити оновлення" aria-label="Повторити оновлення" onClick={() => load(true)}><IconRefresh size={15} /></button></div>}
            {widget.kind === 'reports' ? <ReportsContent rows={rows} summary={reportSummary} loading={loading} openReport={openReport} /> : <>
            {widget.kind === 'calendar' && <>
                <div className="widget-month-nav">
                    <button aria-label="Попередній місяць" title="Попередній місяць" onClick={() => navigateMonth(-1)}><IconChevronLeft size={18} /></button>
                    <button className="widget-month-title" title="Перейти на сьогодні" onClick={jumpToToday}>{DateTime.fromISO(month).setLocale('uk').toFormat('LLLL yyyy')}</button>
                    <button aria-label="Наступний місяць" title="Наступний місяць" onClick={() => navigateMonth(1)}><IconChevronRight size={18} /></button>
                </div>
                <div className="widget-month" role="group" aria-label="Дати календаря">
                    {labels.map(label => <span className="widget-weekday" key={label}>{label}</span>)}
                    {calendarDays.map(date => {
                        const key = date.toISODate()
                        const count = dayCounts.get(key) || 0
                        return (
                            <button
                                key={key}
                                type="button"
                                aria-label={`${date.setLocale('uk').toFormat('d MMMM yyyy')}${count ? `, подій: ${count}` : ''}`}
                                aria-pressed={selected === key}
                                title={count ? `Подій: ${count}. Клік — переглянути, двічі — створити` : 'Клік — переглянути день, двічі — створити подію'}
                                className={`${date.month !== DateTime.fromISO(month).month ? 'outside-month' : ''} ${key === today ? 'is-today' : ''} ${selected === key ? 'is-selected' : ''}`}
                                onClick={() => selectDate(key)}
                                onDoubleClick={() => createDraft(key)}
                            >
                                <span>{date.day}</span>
                                {count > 0 && <i />}
                            </button>
                        )
                    })}
                </div>
            </>}
            <div className="widget-day-heading">
                <div>
                    <strong>{widget.kind === 'calendar' ? DateTime.fromISO(selected).setLocale('uk').toFormat('d MMMM, ccc') : widget.kind === 'agenda' ? 'Найближчі справи' : 'За розкладом'}</strong>
                    <span>{rows.length}{overdueCount > 0 ? ` · прострочено ${overdueCount}` : ''}{loading ? ' · оновлення…' : ''}</span>
                </div>
                <div className="widget-day-heading-actions">
                    {isNotTodayView && (
                        <button type="button" className="widget-today-btn" onClick={jumpToToday} title="Повернутися до сьогоднішньої дати">
                            Сьогодні
                        </button>
                    )}
                    {widget.kind !== 'lessons' && (
                        <button type="button" aria-label="Створити подію або справу" title="Створити подію або справу" onClick={() => createDraft(selected)}>
                            <IconPlus size={19} />
                        </button>
                    )}
                </div>
            </div>
            <div className="widget-items" aria-busy={loading}>
                {rows.map(item => {
                    const isLesson = widget.kind === 'lessons'
                    const startDt = item.start ? DateTime.fromISO(item.start).setZone(TZ) : null
                    const endDt = item.end ? DateTime.fromISO(item.end).setZone(TZ) : null
                    const isLiveLesson = isLesson && startDt && endDt && startDt <= currentNow && endDt > currentNow
                    const isTodayLesson = isLesson && startDt && startDt.toISODate() === today
                    const countdown = isTodayLesson && !isLiveLesson && startDt ? formatLessonCountdown(startDt, currentNow) : ''
                    const lessonTopic = [item.lesson_code, item.lesson_title].filter(Boolean).join(' · ')
                    const accentStyle = !isLesson && item.color
                        ? { borderLeft: `3px solid ${item.color}`, paddingLeft: '7px' }
                        : undefined

                    return (
                        <div
                            className={`widget-item ${isLiveLesson ? 'widget-item--live' : ''} ${item._overdue ? 'widget-item--overdue' : ''}`}
                            style={accentStyle}
                            key={item.occurrence_id || item.id}
                        >
                            {item.kind === 'task' && !item.read_only && (
                                <input
                                    type="checkbox"
                                    aria-label={`Виконано: ${item.title}`}
                                    disabled={saving}
                                    checked={false}
                                    onChange={() => complete(item)}
                                />
                            )}
                            <button
                                className="widget-item-body"
                                onClick={() => isLesson
                                    ? desktopCall('open_widget_lesson', item.id).catch(() => setError('Не вдалося відкрити урок.'))
                                    : open(item)}
                            >
                                <strong>{item.title}</strong>
                                <small className="widget-item-meta">
                                    <span>
                                        {formatItemSchedule(item, widget.kind)}
                                        {item.read_only ? ' · лише перегляд' : ''}
                                        {item.postponed ? ' · перенесено' : ''}
                                    </span>
                                    {item._overdue && <span className="widget-pill widget-pill--overdue">Прострочено</span>}
                                    {isLiveLesson && <span className="widget-pill widget-pill--live">Іде зараз</span>}
                                    {!isLiveLesson && countdown && <span className="widget-pill widget-pill--soon">{countdown}</span>}
                                </small>
                                {lessonTopic && <small>{lessonTopic}</small>}
                            </button>
                        </div>
                    )
                })}
                {!rows.length && (
                    <p className="widget-empty">
                        {loading
                            ? 'Завантаження…'
                            : widget.kind === 'lessons'
                                ? 'Немає активних уроків у розкладі'
                                : widget.kind === 'calendar'
                                    ? 'На цей день нічого не заплановано'
                                    : 'Поки немає справ'}
                    </p>
                )}
            </div>
            </>}
        </div>
        <footer className="widget-footer">
            <button onClick={footerAction.onClick}><IconExternalLink size={14} />{footerAction.label}</button>
            <button
                aria-label="Оновити віджет"
                title="Оновити"
                disabled={refreshing}
                className={refreshing ? 'is-spinning' : ''}
                onClick={() => load(true)}
            >
                <IconRefresh size={15} />
            </button>
        </footer>
        {!widget.locked && <button className="widget-resize" aria-label="Змінити розмір віджета" title="Потягніть, щоб змінити розмір" onPointerDown={event => { event.currentTarget.setPointerCapture(event.pointerId); resizeStart.current = { x: event.screenX, y: event.screenY, width: innerWidth, height: innerHeight, pixelRatio: devicePixelRatio }; setResizeHint({ width: innerWidth, height: innerHeight }) }}><IconArrowDownRight size={14} /></button>}
        {resizeHint && <output ref={resizeOutput} className="widget-resize-hint">{resizeHint.width} × {resizeHint.height}</output>}
        {draft && (
            <div className="widget-dialog-overlay" onClick={event => { if (event.target === event.currentTarget) closeDraft() }}>
                <form className="widget-quick-form" onSubmit={create} aria-label="Створити подію або справу">
                    <header>
                        <strong>{draft.savedItem ? 'Додати нагадування' : draft.kind === 'task' ? 'Нова справа' : 'Нова подія'}</strong>
                        <button type="button" aria-label="Скасувати створення" disabled={saving} onClick={closeDraft}><IconX size={17} /></button>
                    </header>
                    {draftError && <p className="widget-error" role="alert"><span>{draftError}</span></p>}
                    <fieldset disabled={saving || !!draft.savedItem}>
                        <label>
                            Назва
                            <input autoFocus required maxLength={240} value={draft.title} onChange={e => setDraft({ ...draft, title: e.target.value })} placeholder="Що заплановано?" />
                        </label>
                        <div className="widget-form-row">
                            <label>
                                Дата
                                <input required={draft.kind === 'event'} type="date" value={draft.date} onChange={e => setDraft({ ...draft, date: e.target.value })} />
                            </label>
                            <label>
                                Час
                                <input
                                    type="time"
                                    required={!draft.all_day}
                                    disabled={draft.all_day || !draft.date}
                                    value={draft.all_day ? '' : draft.time}
                                    onChange={e => setDraft({ ...draft, time: e.target.value })}
                                />
                            </label>
                        </div>
                        <div className="widget-form-inline-options">
                            <label className="widget-check">
                                <input
                                    type="checkbox"
                                    checked={draft.all_day}
                                    disabled={!draft.date}
                                    onChange={e => setDraft({
                                        ...draft,
                                        all_day: e.target.checked,
                                        time: e.target.checked ? '' : (draft.time || defaultTimeForDate(draft.date)),
                                        reminder: e.target.checked ? '0' : draft.reminder,
                                    })}
                                />
                                Увесь день
                            </label>
                        </div>
                        <label>
                            Тип
                            <select value={draft.kind} onChange={e => setDraft({ ...draft, kind: e.target.value })}>
                                <option value="event">Подія</option>
                                <option value="task">Справа</option>
                            </select>
                        </label>
                        <div className="widget-color-field">
                            <span>Колір</span>
                            <div className="widget-color-swatches" role="group" aria-label="Колір запису">
                                <button
                                    type="button"
                                    className={`widget-color-swatch widget-color-swatch--default ${!draft.color ? 'is-selected' : ''}`}
                                    title="За замовчуванням"
                                    aria-label="Колір за замовчуванням"
                                    aria-pressed={!draft.color}
                                    onClick={() => setDraft({ ...draft, color: null })}
                                >
                                    {!draft.color ? '✓' : ''}
                                </button>
                                {PLANNER_COLORS.map(([name, hex]) => {
                                    const isSelected = (draft.color || '').toLowerCase() === hex.toLowerCase()
                                    return (
                                        <button
                                            key={hex}
                                            type="button"
                                            className={`widget-color-swatch ${isSelected ? 'is-selected' : ''}`}
                                            title={name}
                                            aria-label={name}
                                            aria-pressed={isSelected}
                                            style={{ backgroundColor: hex, color: swatchCheckColor(hex) }}
                                            onClick={() => setDraft({ ...draft, color: hex })}
                                        >
                                            {isSelected ? '✓' : ''}
                                        </button>
                                    )
                                })}
                            </div>
                        </div>
                        {!draft.all_day && draft.date && (
                            <label>
                                <span><IconBell size={14} />Нагадати на комп’ютері</span>
                                <select value={draft.reminder} onChange={e => setDraft({ ...draft, reminder: e.target.value })}>
                                    <option value="0">Без нагадування</option>
                                    <option value="10">За 10 хвилин</option>
                                    <option value="30">За 30 хвилин</option>
                                    <option value="60">За годину</option>
                                </select>
                            </label>
                        )}
                        {calendars.length > 0 && draft.date && <>
                            <label className="widget-check">
                                <input
                                    type="checkbox"
                                    checked={draft.google_enabled}
                                    onChange={e => setDraft({ ...draft, google_enabled: e.target.checked, google_calendar_id: draft.google_calendar_id || calendars.find(c => c.managed)?.id || calendars[0].id })}
                                />
                                Google Календар
                            </label>
                            {draft.google_enabled && (
                                <label>
                                    Календар
                                    <select value={draft.google_calendar_id} onChange={e => setDraft({ ...draft, google_calendar_id: e.target.value })}>
                                        {calendars.map(calendar => <option key={calendar.id} value={calendar.id}>{calendar.name}</option>)}
                                    </select>
                                </label>
                            )}
                        </>}
                    </fieldset>
                    <button className="widget-save" disabled={saving || !draft.title.trim()} type="submit">
                        {saving ? 'Збереження…' : draft.savedItem ? 'Повторити нагадування' : 'Зберегти'}
                    </button>
                </form>
            </div>
        )}
    </article>
}
