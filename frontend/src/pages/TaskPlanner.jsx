import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useLocation, useNavigate } from 'react-router-dom'
import FullCalendar from '@fullcalendar/react'
import dayGridPlugin from '@fullcalendar/daygrid'
import timeGridPlugin from '@fullcalendar/timegrid'
import listPlugin from '@fullcalendar/list'
import interactionPlugin from '@fullcalendar/interaction'
import luxonPlugin from '@fullcalendar/luxon3'
import ukLocale from '@fullcalendar/core/locales/uk'
import { DateTime } from 'luxon'
import { api } from '../api/client'
import PlannerEditor, { syncLabels } from '../components/PlannerEditor'
import PlannerGoogle from '../components/PlannerGoogle'
import PlannerReminderSettings from '../components/PlannerReminderSettings'
import RefreshButton from '../components/RefreshButton'
import PlannerEventMenu from '../components/PlannerEventMenu'
import PlannerEventPreview from '../components/PlannerEventPreview'
import { AppSelect } from '../components/FormControls'
import { useToast } from '../components/ToastProvider'
import { plannerGoogleDefaults } from '../utils/plannerValues'
import './TaskPlanner.css'

const TZ = 'Europe/Kyiv'
const VIEW_STORAGE_KEY = 'sm_planner_view'
const COMPLETED_STORAGE_KEY = 'sm_planner_completed'
const LESSONS_STORAGE_KEY = 'sm_planner_show_lessons'
const VALID_VIEWS = new Set(['timeGridDay', 'timeGridWeek', 'dayGridMonth', 'listMonth'])

const today = () => DateTime.now().setZone(TZ).toISODate()
const defaultEventColor = '#6366f1'
const eventColor = item => item.color || item.calendar_color || defaultEventColor
const eventHasEnded = (item, now) => {
    if (!item.end) return false
    const end = DateTime.fromISO(item.end, { zone: TZ })
    return end.isValid && end.toMillis() <= now
}
const isLightColor = color => {
    if (!color || !color.startsWith('#') || color.length < 7) return false
    const red = parseInt(color.slice(1, 3), 16)
    const green = parseInt(color.slice(3, 5), 16)
    const blue = parseInt(color.slice(5, 7), 16)
    return (red * 299 + green * 587 + blue * 114) / 1000 >= 150
}
const readSavedView = () => {
    try {
        const saved = localStorage.getItem(VIEW_STORAGE_KEY)
        return VALID_VIEWS.has(saved) ? saved : 'timeGridWeek'
    } catch (_) {
        return 'timeGridWeek'
    }
}
const readSavedBool = (key, fallback = false) => {
    try {
        const raw = localStorage.getItem(key)
        if (raw === null) return fallback
        return raw === 'true'
    } catch (_) {
        return fallback
    }
}

const plugins = [dayGridPlugin, timeGridPlugin, listPlugin, interactionPlugin, luxonPlugin]
const timeGridEventContent = info => {
    const { start, end, allDay, title } = info.event
    const time = !allDay && start
        ? `${DateTime.fromJSDate(start).setZone(TZ).toFormat('HH:mm')}${end ? ` - ${DateTime.fromJSDate(end).setZone(TZ).toFormat('HH:mm')}` : ''}`
        : null
    return <div className="planner-calendar-event"><div className="planner-calendar-event-title">{title}</div>{time && <div className="planner-calendar-event-time">{time}</div>}</div>
}

export default function TaskPlanner() {
    const location = useLocation()
    const navigate = useNavigate()
    const { showToast } = useToast()
    const calendar = useRef(null)
    const calendarShell = useRef(null)
    const quickAddInputRef = useRef(null)
    const lessonPreviewRef = useRef(null)

    const [bucket, setBucket] = useState('calendar')
    const [view, setView] = useState(readSavedView)
    const [clock, setClock] = useState(() => DateTime.now().toMillis())
    const [range, setRange] = useState({ start: today(), end: DateTime.now().setZone(TZ).plus({ days: 7 }).toISODate(), title: '' })
    const [selectedDay, setSelectedDay] = useState(today())
    const [items, setItems] = useState([])
    const itemsRef = useRef(items)
    itemsRef.current = items
    const [total, setTotal] = useState(0)
    const [bucketCounts, setBucketCounts] = useState({ undated: 0, overdue: 0, reminders: 0, trash: 0 })
    const [search, setSearch] = useState('')
    const [query, setQuery] = useState('')
    const [source, setSource] = useState('')
    const [completed, setCompleted] = useState(() => readSavedBool(COMPLETED_STORAGE_KEY, false))
    const [showLessons, setShowLessons] = useState(() => readSavedBool(LESSONS_STORAGE_KEY, true))
    const [calendarLessons, setCalendarLessons] = useState([])
    const [lessonPreview, setLessonPreview] = useState(null)
    const [settingsOpen, setSettingsOpen] = useState(false)
    const [googleStatus, setGoogleStatus] = useState(null)
    const [reminderSettings, setReminderSettings] = useState(null)

    // Стан швидкого додавання задачі, масових дій і діалогів
    const [quickTitle, setQuickTitle] = useState('')
    const [quickSaving, setQuickSaving] = useState(false)
    const [bulkBusy, setBulkBusy] = useState('')
    const [confirmEmptyTrash, setConfirmEmptyTrash] = useState(false)

    const [editor, setEditor] = useState(null)
    const [editorAnchor, setEditorAnchor] = useState(null)
    const [contextMenu, setContextMenu] = useState(null)
    const [preview, setPreview] = useState(null)
    const [contextBusy, setContextBusy] = useState(false)
    const [loading, setLoading] = useState(false)
    const [loaded, setLoaded] = useState(false)
    const [manualRefreshing, setManualRefreshing] = useState(false)
    const manualRefreshInFlight = useRef(false)
    const [error, setError] = useState('')
    const [refresh, setRefresh] = useState(0)

    const changed = useCallback(() => setRefresh(n => n + 1), [])
    const refreshManually = useCallback(() => {
        if (manualRefreshInFlight.current) return
        manualRefreshInFlight.current = true
        setManualRefreshing(true)
        changed()
    }, [changed])
    const closeContextMenu = useCallback(() => setContextMenu(null), [])
    const closePreview = useCallback(() => {
        setPreview(null)
        setLessonPreview(null)
    }, [])

    // Зберігаємо вигляд календаря, фільтр «Виконані» і показ уроків між переходами
    useEffect(() => {
        try { localStorage.setItem(VIEW_STORAGE_KEY, view) } catch (_) {}
    }, [view])
    useEffect(() => {
        try { localStorage.setItem(COMPLETED_STORAGE_KEY, String(completed)) } catch (_) {}
    }, [completed])
    useEffect(() => {
        try { localStorage.setItem(LESSONS_STORAGE_KEY, String(showLessons)) } catch (_) {}
    }, [showLessons])

    // Одноразово підтягуємо статус Google і налаштування нагадувань, щоб редактор відкривався миттєво
    useEffect(() => {
        const controller = new AbortController()
        api.get('/planner/google/status', { signal: controller.signal }).then(setGoogleStatus).catch(() => {})
        api.get('/planner/reminder-settings', { signal: controller.signal }).then(setReminderSettings).catch(() => {})
        return () => controller.abort()
    }, [])

    // Оновлюємо розмір FullCalendar при зміні ширини контейнера або відкритті налаштувань
    useEffect(() => {
        if (bucket !== 'calendar' || !calendarShell.current) return
        let width = 0, height = 0, frame
        const observer = new ResizeObserver(entries => {
            const { width: nextWidth, height: nextHeight } = entries[0].contentRect
            if (nextWidth === width && nextHeight === height) return
            width = nextWidth
            height = nextHeight
            cancelAnimationFrame(frame)
            frame = requestAnimationFrame(() => calendar.current?.getApi().updateSize())
        })
        observer.observe(calendarShell.current)
        return () => { observer.disconnect(); cancelAnimationFrame(frame) }
    }, [bucket, settingsOpen])

    useEffect(() => { const timer = setTimeout(() => setQuery(search), 250); return () => clearTimeout(timer) }, [search])

    // Завантаження списку задач і лічильників вкладок
    useEffect(() => {
        const controller = new AbortController()
        const params = new URLSearchParams({ bucket, start: range.start, end: range.end, q: query, source, completed, limit: 500 })
        setLoading(true)
        Promise.all([
            api.get(`/tasks?${params}`, { signal: controller.signal }),
            api.get('/tasks/counts', { signal: controller.signal }).catch(() => null),
        ]).then(([data, counts]) => {
            if (controller.signal.aborted) return
            if (!Array.isArray(data?.items)) throw new Error('Некоректний список задач')
            setItems(data.items)
            setTotal(data.total)
            if (counts && typeof counts === 'object') {
                setBucketCounts(counts)
            }
            setLoaded(true)
            setError(previous => previous === 'Не вдалося завантажити задачі. Спробуйте оновити список.' ? '' : previous)
        }).catch(err => {
            if (err.name !== 'AbortError') setError('Не вдалося завантажити задачі. Спробуйте оновити список.')
        }).finally(() => {
            if (!controller.signal.aborted) {
                setLoading(false)
                setManualRefreshing(false)
                manualRefreshInFlight.current = false
            }
        })
        return () => controller.abort()
    }, [bucket, range.start, range.end, query, source, completed, refresh])

    // Завантаження уроків Logika для показу в сітці календаря (коли перемикач «Уроки» активний)
    useEffect(() => {
        if (bucket !== 'calendar' || !showLessons) {
            setCalendarLessons([])
            return undefined
        }
        const controller = new AbortController()
        const params = new URLSearchParams({ start: range.start, end: range.end })
        api.get(`/tasks/lessons?${params}`, { signal: controller.signal })
            .then(data => {
                if (!controller.signal.aborted && Array.isArray(data?.items)) {
                    setCalendarLessons(data.items)
                }
            })
            .catch(() => {})
        return () => controller.abort()
    }, [bucket, showLessons, range.start, range.end, refresh])

    useEffect(() => {
        const update = () => { if (!document.hidden) { setClock(DateTime.now().toMillis()); changed() } }
        const timer = setInterval(update, 60000)
        window.addEventListener('focus', update)
        return () => { clearInterval(timer); window.removeEventListener('focus', update) }
    }, [changed])

    // Закриття міні-картки уроку Logika при кліку поза нею або Esc
    useEffect(() => {
        if (!lessonPreview) return undefined
        const dismiss = event => { if (!lessonPreviewRef.current?.contains(event.target)) setLessonPreview(null) }
        const onKey = event => { if (event.key === 'Escape') setLessonPreview(null) }
        document.addEventListener('pointerdown', dismiss)
        document.addEventListener('keydown', onKey)
        return () => {
            document.removeEventListener('pointerdown', dismiss)
            document.removeEventListener('keydown', onKey)
        }
    }, [lessonPreview])

    // Зручні гарячі клавіші навігації (коли фокус не в полі введення і немає відкритих вікон)
    useEffect(() => {
        const onKeyDown = (event) => {
            if (editor || preview || lessonPreview || contextMenu) return
            if (event.ctrlKey || event.metaKey || event.altKey) return
            const target = event.target
            if (target instanceof Element && target.closest('input, textarea, select, [contenteditable], dialog')) return

            if (bucket === 'calendar' && calendar.current) {
                if (event.key === 'ArrowLeft') {
                    event.preventDefault()
                    calendar.current.getApi().prev()
                    return
                }
                if (event.key === 'ArrowRight') {
                    event.preventDefault()
                    calendar.current.getApi().next()
                    return
                }
                if (event.key === 't' || event.key === 'T' || event.key === 'е' || event.key === 'Е') {
                    event.preventDefault()
                    calendar.current.getApi().today()
                    setSelectedDay(today())
                    return
                }
            }
            if ((event.key === 'n' || event.key === 'N' || event.key === 'т' || event.key === 'Т') && quickAddInputRef.current) {
                event.preventDefault()
                quickAddInputRef.current.focus()
            }
        }
        window.addEventListener('keydown', onKeyDown)
        return () => window.removeEventListener('keydown', onKeyDown)
    }, [bucket, editor, preview, lessonPreview, contextMenu])

    const mutate = async (item, values) => {
        setError('')
        try {
            await api.patch(`/tasks/${item.id}`, { ...values, revision: item.revision })
            changed()
            return true
        } catch (err) {
            setError(typeof err.data?.detail === 'string' ? err.data.detail : 'Не вдалося зберегти зміни')
            changed()
            return false
        }
    }

    // Об'єднуємо задачі/події з опціональними уроками Logika для FullCalendar
    const events = useMemo(() => {
        const taskEvents = items.filter(item => item.start).map(item => ({
            id: item.occurrence_id || item.id,
            title: `${item.status === 'done' ? '✓ ' : ''}${item.title}`,
            start: item.start,
            end: item.end,
            allDay: item.all_day,
            backgroundColor: eventColor(item),
            editable: !item.read_only && !item.recurrence?.length,
            classNames: [
                item.read_only ? 'planner-readonly-event' : '',
                item.status === 'done' ? 'planner-done' : '',
                eventHasEnded(item, clock) ? 'planner-past-event' : '',
                isLightColor(eventColor(item)) ? 'planner-event-light' : '',
            ],
            extendedProps: { item, isLogikaLesson: false },
        }))
        if (!showLessons || calendarLessons.length === 0) return taskEvents
        const lessonEvents = calendarLessons.map(lesson => ({
            id: lesson.id,
            title: `🎓 ${lesson.group_name}`,
            start: lesson.start,
            end: lesson.end,
            allDay: false,
            backgroundColor: '#0f766e',
            borderColor: '#14b8a6',
            editable: false,
            classNames: [
                'planner-logika-lesson',
                lesson.is_paused ? 'planner-logika-paused' : '',
                eventHasEnded(lesson, clock) ? 'planner-past-event' : '',
            ],
            extendedProps: { lesson, isLogikaLesson: true },
        }))
        return [...taskEvents, ...lessonEvents]
    }, [items, calendarLessons, showLessons, clock])

    const contextItem = contextMenu ? items.find(item => (item.occurrence_id || item.id) === contextMenu.itemId) : null
    const previewItem = preview ? items.find(item => (item.occurrence_id || item.id) === preview.itemId) : null

    const updateEventColor = async (item, color) => {
        setContextBusy(true)
        setError('')
        try {
            const updated = await api.patch(`/tasks/${item.id}/color`, { revision: item.revision, color })
            setItems(current => current.map(entry => entry.id === item.id ? { ...entry, color: updated.color, revision: updated.revision, ...(entry.series_master ? { series_master: { ...entry.series_master, color: updated.color, revision: updated.revision } } : {}) } : entry))
            closeContextMenu()
            changed()
        } catch (err) {
            setError(typeof err.data?.detail === 'string' ? err.data.detail : 'Не вдалося змінити колір події')
            closeContextMenu()
            changed()
        } finally { setContextBusy(false) }
    }

    const deleteFromContext = async item => {
        if (item.read_only) return
        if (item.recurrence?.length && !window.confirm('Видалити всю серію повторюваних подій?')) return
        setContextBusy(true)
        setError('')
        try {
            await api.delete(`/tasks/${item.id}?revision=${item.revision}`)
            setItems(current => current.filter(entry => entry.id !== item.id))
            closeContextMenu()
            closePreview()
            changed()
        } catch (err) {
            setError(typeof err.data?.detail === 'string' ? err.data.detail : 'Не вдалося видалити подію')
            closeContextMenu()
            closePreview()
            changed()
        } finally { setContextBusy(false) }
    }

    const toggleTaskDoneFromPreview = async (item) => {
        setContextBusy(true)
        try {
            const nextStatus = item.status === 'done' ? 'open' : 'done'
            const ok = await mutate(item, { status: nextStatus })
            if (ok) {
                showToast({ type: 'success', text: nextStatus === 'done' ? 'Задачу позначено виконаною' : 'Задачу повернуто в роботу' })
                closePreview()
            }
        } finally {
            setContextBusy(false)
        }
    }

    const moveItemTomorrowFromPreview = async (item) => {
        if (!item.date) return
        const nextDate = DateTime.fromISO(item.date).plus({ days: 1 }).toISODate()
        setContextBusy(true)
        try {
            const ok = await mutate(item, { date: nextDate })
            if (ok) {
                showToast({ type: 'success', text: `Перенесено на ${DateTime.fromISO(nextDate).toFormat('dd.LL')}` })
                closePreview()
            }
        } finally {
            setContextBusy(false)
        }
    }

    // Швидке додавання задачі прямо з правої панелі без відкриття модального вікна
    const handleQuickAdd = async (event) => {
        event.preventDefault()
        const title = quickTitle.trim()
        if (!title || quickSaving) return
        setQuickSaving(true)
        setError('')
        try {
            const targetDate = bucket === 'undated' ? null : selectedDay
            const base = {
                title,
                kind: 'task',
                date: targetDate,
                end_date: targetDate,
                timezone: TZ,
                google_enabled: false,
            }
            const withDefaults = googleStatus
                ? plannerGoogleDefaults(base, {}, googleStatus, undefined)
                : base
            await api.post('/tasks', {
                title: withDefaults.title,
                kind: 'task',
                date: withDefaults.date || null,
                end_date: withDefaults.date || null,
                timezone: TZ,
                google_enabled: Boolean(withDefaults.date && withDefaults.google_enabled),
                google_calendar_id: withDefaults.date && withDefaults.google_enabled ? withDefaults.google_calendar_id : null,
            })
            setQuickTitle('')
            changed()
            showToast({ type: 'success', text: 'Задачу додано' })
        } catch (err) {
            setError(typeof err.data?.detail === 'string' ? err.data.detail : 'Не вдалося додати задачу')
        } finally {
            setQuickSaving(false)
        }
    }

    // Масове перенесення всіх прострочених задач на сьогодні
    const handleMoveOverdueToday = async () => {
        if (bulkBusy) return
        setBulkBusy('overdue')
        setError('')
        try {
            const res = await api.post('/tasks/overdue/move-today', {})
            showToast({ type: 'success', text: res.message || 'Прострочені задачі перенесено на сьогодні' })
            changed()
        } catch (err) {
            setError(typeof err.data?.detail === 'string' ? err.data.detail : 'Не вдалося перенести задачі')
        } finally {
            setBulkBusy('')
        }
    }

    // Швидке відновлення однієї задачі прямо зі списку кошика
    const handleRestoreRow = async (item) => {
        if (bulkBusy) return
        setBulkBusy(`restore:${item.id}`)
        setError('')
        try {
            await api.post(`/tasks/${item.id}/restore`, { revision: item.revision })
            showToast({ type: 'success', text: `Відновлено: ${item.title}` })
            changed()
        } catch (err) {
            setError(typeof err.data?.detail === 'string' ? err.data.detail : 'Не вдалося відновити задачу')
        } finally {
            setBulkBusy('')
        }
    }

    // Остаточне очищення кошика
    const handleEmptyTrash = async () => {
        if (bulkBusy) return
        setBulkBusy('trash')
        setError('')
        try {
            const res = await api.delete('/tasks/trash')
            setConfirmEmptyTrash(false)
            showToast({ type: 'success', text: res.message || 'Кошик очищено' })
            changed()
        } catch (err) {
            setError(typeof err.data?.detail === 'string' ? err.data.detail : 'Не вдалося очистити кошик')
        } finally {
            setBulkBusy('')
        }
    }

    const drop = async info => {
        const event = info.event
        if (event.extendedProps.isLogikaLesson) {
            info.revert()
            return
        }
        const start = DateTime.fromJSDate(event.start).setZone(TZ)
        const end = DateTime.fromJSDate(event.end || event.start).setZone(TZ)
        if (!await mutate(event.extendedProps.item, {
            date: start.toISODate(),
            time: event.allDay ? null : start.toFormat('HH:mm'),
            end_date: (event.allDay ? end.minus({ days: 1 }) : end).toISODate(),
            end_time: event.allDay ? null : end.toFormat('HH:mm'),
            timezone: TZ,
        })) info.revert()
    }

    const openEditor = (item, anchor = null) => {
        setLessonPreview(null)
        setEditorAnchor(anchor)
        setEditor(item.series_master || item)
    }

    useEffect(() => {
        const params = new URLSearchParams(location.search)
        const itemId = params.get('item_id')
        const targetDate = DateTime.fromISO(params.get('date') || '')
        if (targetDate.isValid && targetDate.toISODate() === params.get('date')) {
            setSelectedDay(targetDate.toISODate())
            calendar.current?.getApi().gotoDate(targetDate.toISODate())
        }
        if (['overdue', 'reminders'].includes(params.get('bucket'))) {
            setEditor(null); setPreview(null); setLessonPreview(null); setContextMenu(null)
            setBucket(params.get('bucket'))
            setSearch(''); setQuery(''); setSource('')
            changed()
        }
        if (!itemId) return
        const controller = new AbortController()
        setError('')
        api.get(`/tasks/${encodeURIComponent(itemId)}`, { signal: controller.signal }).then(item => {
            if (controller.signal.aborted) return
            setBucket('calendar')
            setSearch(''); setQuery(''); setSource('')
            if (item.date) {
                setSelectedDay(item.date)
                calendar.current?.getApi().gotoDate(item.date)
            }
            openEditor(item)
        }).catch(err => {
            if (err.name !== 'AbortError') setError('Задачу зі сповіщення вже видалено або вона недоступна.')
        })
        return () => controller.abort()
    }, [location.key])

    const anchorFromElement = element => { const box = element.getBoundingClientRect(); return { x: box.left, y: box.bottom } }
    const newItem = (date = selectedDay, time = '', anchor = null, kind = 'task', extra = {}) => openEditor({ date, time, kind, ...extra }, anchor)

    const rows = bucket === 'calendar' ? items.filter(item => {
        const start = item.time ? DateTime.fromISO(item.start).setZone(TZ).toISODate() : item.date
        const end = item.time ? DateTime.fromISO(item.end).setZone(TZ).minus({ milliseconds: 1 }).toISODate() : item.end_date
        return start <= selectedDay && end >= selectedDay
    }) : items

    const googleConnections = googleStatus?.connections || (googleStatus?.connection ? [googleStatus.connection] : [])
    const googleConnected = googleConnections.length > 0

    const row = item => <article
        className={`planner-row ${item.status === 'done' ? 'planner-done' : ''} ${eventHasEnded(item, clock) ? 'planner-past-event' : ''}`}
        style={item.color ? { borderLeft: `3px solid ${item.color}`, paddingLeft: '9px' } : undefined}
        key={item.occurrence_id || item.id}
    >
        {item.kind === 'task' && !item.read_only && !item.deleted_at
            ? <input aria-label={`Виконано: ${item.title}`} type="checkbox" checked={item.status === 'done'} onChange={e => mutate(item, { status: e.target.checked ? 'done' : 'open' })} />
            : <span className="planner-dot" style={{ background: eventColor(item) }} />}
        <button className="planner-row-body" onClick={event => openEditor(item, anchorFromElement(event.currentTarget))}>
            <strong>{item.title}</strong>
            <small>{item.date ? `${DateTime.fromISO(item.date).toFormat('dd.LL')} · ${item.time || 'Увесь день'}` : 'Без дати'}</small>
            <small>{item.read_only ? 'Google · лише перегляд' : syncLabels[item.sync_state] || 'Очікує синхронізації'}</small>
        </button>
        {item.deleted_at && !item.read_only && (
            <button
                type="button"
                className="btn btn-secondary btn-sm planner-row-restore"
                disabled={bulkBusy === `restore:${item.id}`}
                onClick={() => handleRestoreRow(item)}
            >
                {bulkBusy === `restore:${item.id}` ? '…' : 'Відновити'}
            </button>
        )}
        {item.kind === 'event' && !item.deleted_at && (
            <button
                className="planner-prepare"
                title="Створити задачу підготовки"
                onClick={event => openEditor({ title: `Підготовка: ${item.title}`, parent_id: item.id, date: DateTime.fromISO(item.date).minus({ days: 1 }).toISODate() }, anchorFromElement(event.currentTarget))}
            >
                + Підготовка
            </button>
        )}
    </article>

    const tabsConfig = [
        { key: 'calendar', label: 'Календар', count: 0, urgent: false },
        { key: 'undated', label: 'Без дати', count: bucketCounts.undated || 0, urgent: false },
        { key: 'overdue', label: 'Прострочені', count: bucketCounts.overdue || 0, urgent: true },
        { key: 'reminders', label: 'Пропущені нагадування', count: bucketCounts.reminders || 0, urgent: true },
        { key: 'trash', label: 'Кошик', count: bucketCounts.trash || 0, urgent: false },
    ]

    return <div className="planner">
        {/* Єдина компактна верхня панель Задачника в один рядок */}
        <header className="planner-topbar">
            <h2 className="planner-topbar-title">Задачник</h2>

            <div className="planner-tabs" role="group" aria-label="Розділ задачника">
                {tabsConfig.map(({ key, label, count, urgent }) => (
                    <button
                        key={key}
                        className={key === bucket ? 'active' : ''}
                        onClick={() => {
                            setBucket(key)
                            setConfirmEmptyTrash(false)
                        }}
                    >
                        <span>{label}</span>
                        {count > 0 && (
                            <span className={`planner-tab-badge ${urgent ? 'urgent' : ''}`}>{count}</span>
                        )}
                    </button>
                ))}
            </div>

            <input
                className="planner-topbar-search"
                aria-label="Пошук задач"
                placeholder="Знайти задачу…"
                value={search}
                onChange={e => setSearch(e.target.value)}
            />

            <AppSelect
                menuClassName="planner-filter-menu"
                className="planner-filter-select"
                ariaLabel="Джерело задач"
                value={source}
                onChange={setSource}
                options={[
                    { value: '', label: 'Усі джерела' },
                    { value: 'local', label: 'Створені тут' },
                    { value: 'google', label: 'Із Google' },
                ]}
            />

            {bucket === 'calendar' && (
                <button
                    type="button"
                    className={`planner-lessons-toggle ${showLessons ? 'active' : ''}`}
                    aria-pressed={showLessons}
                    onClick={() => setShowLessons(prev => !prev)}
                    title="Показувати уроки з локального розкладу Logika у сітці календаря"
                >
                    <span>🎓 Уроки</span>
                </button>
            )}

            <button type="button" className="planner-completed-toggle" role="switch" aria-checked={completed} onClick={() => setCompleted(value => !value)}>
                <span className="planner-completed-track"><span className="planner-completed-thumb" /></span>
                <span>Виконані</span>
            </button>

            <div className="planner-actions planner-topbar-actions">
                <button
                    type="button"
                    className={`btn btn-secondary planner-settings-trigger ${settingsOpen ? 'active' : ''}`}
                    onClick={() => setSettingsOpen(prev => !prev)}
                    aria-expanded={settingsOpen}
                    title="Підключення Google Календаря та налаштування нагадувань"
                >
                    <span className={`planner-status-dot ${googleConnected ? 'connected' : ''}`} aria-hidden="true" />
                    <span>Підключення</span>
                </button>
                <RefreshButton iconOnly onClick={refreshManually} busy={manualRefreshing} />
                <button className="btn btn-primary planner-create-btn" onClick={event => newItem(selectedDay, '', anchorFromElement(event.currentTarget))}>+ Створити</button>
            </div>
        </header>

        {/* Компактна висувна панель підключення Google і нагадувань — не забирає висоту календаря */}
        {settingsOpen && (
            <div className="planner-settings-drawer">
                <PlannerGoogle onChanged={changed} onStatus={setGoogleStatus} embedded />
                <PlannerReminderSettings
                    onChanged={changed}
                    onSettings={setReminderSettings}
                    initialSettings={reminderSettings}
                    calendars={googleStatus?.calendars || []}
                    embedded
                />
            </div>
        )}

        {error && <p className="planner-error" role="alert">{error}</p>}
        {total > 500 && <p className="planner-error">Показано перші 500 записів. Уточніть пошук або період.</p>}

        <div className={`planner-layout ${bucket !== 'calendar' ? 'planner-list-layout' : ''}`} aria-busy={loading}>
            {bucket === 'calendar' && <section ref={calendarShell} className={`planner-calendar ${view === 'dayGridMonth' ? 'planner-calendar--month' : ''}`} aria-label="Календар задач">
                <div className="planner-calendar-toolbar">
                    <div className="planner-actions">
                        <button className="btn btn-secondary" aria-label="Попередній період" title="Попередній (←)" onClick={() => calendar.current.getApi().prev()}>‹</button>
                        <button className="btn btn-secondary" title="Сьогодні (T)" onClick={() => { calendar.current.getApi().today(); setSelectedDay(today()) }}>Сьогодні</button>
                        <button className="btn btn-secondary" aria-label="Наступний період" title="Наступний (→)" onClick={() => calendar.current.getApi().next()}>›</button>
                    </div>
                    <strong>{range.title}</strong>
                    <div className="planner-view-buttons" role="group" aria-label="Вигляд календаря">
                        {[['timeGridDay', 'День'], ['timeGridWeek', 'Тиждень'], ['dayGridMonth', 'Місяць'], ['listMonth', 'Список']].map(([value, label]) => (
                            <button
                                key={value}
                                type="button"
                                aria-pressed={view === value}
                                onClick={() => { setView(value); calendar.current.getApi().changeView(value) }}
                            >
                                {label}
                            </button>
                        ))}
                    </div>
                </div>

                <FullCalendar
                    ref={calendar}
                    initialDate={selectedDay}
                    plugins={plugins}
                    locale={ukLocale}
                    timeZone={TZ}
                    initialView={view}
                    views={{
                        timeGridWeek: { eventContent: timeGridEventContent },
                        timeGridDay: { eventContent: timeGridEventContent },
                    }}
                    firstDay={1}
                    headerToolbar={false}
                    height="100%"
                    nowIndicator
                    eventInteractive
                    selectable
                    selectMirror
                    unselectAuto
                    eventMinHeight={28}
                    eventShortHeight={36}
                    displayEventEnd={false}
                    eventTimeFormat={{ hour: '2-digit', minute: '2-digit', hour12: false }}
                    editable
                    eventDurationEditable
                    slotLabelInterval="01:00:00"
                    slotLabelFormat={{ hour: '2-digit', minute: '2-digit', hour12: false }}
                    slotMinTime="06:00:00"
                    slotMaxTime="24:00:00"
                    scrollTime="09:00:00"
                    allDayText="Весь день"
                    dayMaxEvents={view === 'dayGridMonth' ? 3 : false}
                    events={events}
                    datesSet={info => {
                        const start = info.startStr.slice(0, 10)
                        const end = info.endStr.slice(0, 10)
                        setRange({ start, end, title: info.view.title })
                        setSelectedDay(day => day >= start && day < end ? day : start)
                    }}
                    select={info => {
                        // Протягування мишкою створює подію одразу з обраним проміжком часу
                        const start = DateTime.fromJSDate(info.start).setZone(TZ)
                        const rawEnd = DateTime.fromJSDate(info.end).setZone(TZ)
                        const end = info.allDay ? rawEnd.minus({ days: 1 }) : rawEnd
                        setSelectedDay(start.toISODate())
                        const anchor = info.jsEvent ? { x: info.jsEvent.clientX, y: info.jsEvent.clientY } : null
                        newItem(
                            start.toISODate(),
                            info.allDay ? '' : start.toFormat('HH:mm'),
                            anchor,
                            'event',
                            {
                                end_date: end.toISODate(),
                                end_time: info.allDay ? '' : end.toFormat('HH:mm'),
                            }
                        )
                    }}
                    dateClick={info => {
                        const value = DateTime.fromJSDate(info.date).setZone(TZ)
                        setSelectedDay(value.toISODate())
                        newItem(
                            value.toISODate(),
                            info.allDay ? '' : value.toFormat('HH:mm'),
                            { x: info.jsEvent.clientX, y: info.jsEvent.clientY },
                            'event'
                        )
                    }}
                    dayCellClassNames={info => DateTime.fromJSDate(info.date).setZone(TZ).toISODate() === selectedDay ? ['planner-selected-day'] : []}
                    dayHeaderClassNames={info => ['timeGridWeek', 'timeGridDay'].includes(info.view.type) ? ['planner-clickable-day-header', ...(DateTime.fromJSDate(info.date).setZone(TZ).toISODate() === selectedDay ? ['planner-selected-day-header'] : [])] : []}
                    dayHeaderContent={info => ['timeGridWeek', 'timeGridDay'].includes(info.view.type)
                        ? <button type="button" className="planner-day-header-button" aria-pressed={DateTime.fromJSDate(info.date).setZone(TZ).toISODate() === selectedDay} onClick={() => { setSelectedDay(DateTime.fromJSDate(info.date).setZone(TZ).toISODate()); closePreview(); closeContextMenu() }}>{info.text}</button>
                        : info.text}
                    eventDidMount={info => {
                        info.el.title = info.event.title
                        if (info.event.extendedProps.isLogikaLesson) return
                        info.el.oncontextmenu = event => {
                            event.preventDefault()
                            event.stopPropagation()
                            const box = info.el.getBoundingClientRect()
                            closePreview()
                            setContextMenu({ itemId: info.event.id, x: event.clientX || box.left, y: event.clientY || box.top })
                        }
                    }}
                    eventWillUnmount={info => { info.el.oncontextmenu = null }}
                    eventClick={info => {
                        const clickedDate = info.jsEvent.target.closest('[data-date]')?.getAttribute('data-date') || DateTime.fromJSDate(info.event.start).setZone(TZ).toISODate()
                        setSelectedDay(clickedDate)
                        const box = info.el.getBoundingClientRect()
                        closeContextMenu()

                        // Клік по уроку Logika показує компактну картку зі швидкими діями
                        if (info.event.extendedProps.isLogikaLesson) {
                            setPreview(null)
                            setLessonPreview({
                                lesson: info.event.extendedProps.lesson,
                                anchor: { left: box.left, right: box.right, top: box.top },
                            })
                            return
                        }

                        if (info.jsEvent.detail > 1) {
                            closePreview()
                            const item = itemsRef.current.find(value => (value.occurrence_id || value.id) === info.event.id)
                            if (item) openEditor(item, { x: info.jsEvent.clientX, y: info.jsEvent.clientY })
                            return
                        }
                        setLessonPreview(null)
                        setPreview({ itemId: info.event.id, anchor: { left: box.left, right: box.right, top: box.top } })
                    }}
                    eventDrop={drop}
                    eventResize={drop}
                    eventAllow={(_, event) => !event.extendedProps.isLogikaLesson && !event.extendedProps.item.read_only && !event.extendedProps.item.recurrence?.length}
                />
            </section>}

            <aside className="planner-day">
                <header>
                    <h3>{bucket === 'calendar' ? DateTime.fromISO(selectedDay).setLocale('uk').toFormat('cccc, d MMMM') : ({ calendar: 'Найближчі справи', undated: 'Без дати', overdue: 'Потребують уваги', reminders: 'Пропущені нагадування', trash: 'Видалені задачі' })[bucket]}</h3>
                    <span>{rows.length}</span>
                </header>

                {/* Швидке створення задачі по Enter прямо в панелі */}
                {(bucket === 'calendar' || bucket === 'undated') && (
                    <form className="planner-quick-add" onSubmit={handleQuickAdd}>
                        <input
                            ref={quickAddInputRef}
                            type="text"
                            value={quickTitle}
                            onChange={event => setQuickTitle(event.target.value)}
                            placeholder={bucket === 'undated' ? '+ Швидка задача без дати…' : '+ Швидка задача на цей день…'}
                            aria-label="Швидке додавання задачі"
                            disabled={quickSaving}
                            maxLength={240}
                        />
                        <button
                            type="submit"
                            className="planner-quick-add-btn"
                            disabled={!quickTitle.trim() || quickSaving}
                            title="Додати задачу (Enter)"
                            aria-label="Додати задачу"
                        >
                            {quickSaving ? '…' : '+'}
                        </button>
                    </form>
                )}

                {/* Масова дія для вкладки «Прострочені» */}
                {bucket === 'overdue' && rows.length > 0 && (
                    <div className="planner-bucket-action-bar">
                        <button
                            type="button"
                            className="btn btn-primary btn-sm"
                            disabled={bulkBusy === 'overdue'}
                            onClick={handleMoveOverdueToday}
                        >
                            {bulkBusy === 'overdue' ? 'Переношу…' : `Перенести всі на сьогодні (${rows.length})`}
                        </button>
                    </div>
                )}

                {/* Масова дія для вкладки «Кошик» з вбудованим підтвердженням */}
                {bucket === 'trash' && rows.length > 0 && (
                    <div className="planner-bucket-action-bar">
                        {confirmEmptyTrash ? (
                            <>
                                <span className="planner-trash-confirm-text">Видалити назавжди?</span>
                                <button
                                    type="button"
                                    className="btn btn-secondary btn-sm"
                                    disabled={bulkBusy === 'trash'}
                                    onClick={() => setConfirmEmptyTrash(false)}
                                >
                                    Скасувати
                                </button>
                                <button
                                    type="button"
                                    className="btn btn-sm broadcast-btn-danger-solid"
                                    disabled={bulkBusy === 'trash'}
                                    onClick={handleEmptyTrash}
                                >
                                    {bulkBusy === 'trash' ? 'Очищую…' : 'Так, очистити'}
                                </button>
                            </>
                        ) : (
                            <button
                                type="button"
                                className="btn btn-secondary btn-sm"
                                onClick={() => setConfirmEmptyTrash(true)}
                            >
                                Очистити кошик
                            </button>
                        )}
                    </div>
                )}

                {rows.map(row)}
                {!rows.length && <div className="planner-empty"><p>{loading && !loaded ? 'Завантаження…' : bucket === 'trash' ? 'Кошик порожній' : 'Тут поки немає задач'}</p>{bucket !== 'trash' && <button className="btn btn-secondary" onClick={event => newItem(bucket === 'undated' ? '' : selectedDay, '', anchorFromElement(event.currentTarget))}>+ Додати задачу</button>}</div>}
            </aside>
        </div>

        {/* Картка перегляду уроку Logika у сітці календаря */}
        {lessonPreview && (
            <section
                ref={lessonPreviewRef}
                className="planner-event-preview planner-lesson-preview"
                role="dialog"
                aria-label={`Урок: ${lessonPreview.lesson.group_name}`}
                style={{
                    left: Math.max(8, Math.min(
                        lessonPreview.anchor.right + 12 + 340 <= window.innerWidth
                            ? lessonPreview.anchor.right + 12
                            : lessonPreview.anchor.left - 352,
                        window.innerWidth - 356
                    )),
                    top: Math.max(8, Math.min(lessonPreview.anchor.top, window.innerHeight - 230)),
                }}
            >
                <div className="planner-event-preview__actions">
                    <button type="button" aria-label="Закрити" title="Закрити" onClick={() => setLessonPreview(null)}>×</button>
                </div>
                <div className="planner-event-preview__main">
                    <span className="planner-event-preview__marker" style={{ background: '#14b8a6' }} aria-hidden="true" />
                    <div className="planner-event-preview__content">
                        <h3>{lessonPreview.lesson.group_name}</h3>
                        <p className="planner-event-preview__schedule">
                            {DateTime.fromISO(lessonPreview.lesson.date).setLocale('uk').toFormat('cccc, d LLLL')} · {lessonPreview.lesson.time} – {lessonPreview.lesson.end_time}
                        </p>
                        <p className="planner-event-preview__meta">
                            🎓 Урок Logika{lessonPreview.lesson.course ? ` · ${lessonPreview.lesson.course}` : ''}
                            {lessonPreview.lesson.is_postponed ? ' · Перенесено' : ''}
                        </p>
                        {(lessonPreview.lesson.lesson_code || lessonPreview.lesson.lesson_title) && (
                            <p className="planner-event-preview__meta">
                                {lessonPreview.lesson.lesson_code ? `${lessonPreview.lesson.lesson_code}: ` : ''}
                                {lessonPreview.lesson.lesson_title}
                            </p>
                        )}
                        <div className="planner-event-preview__quick-actions">
                            <button
                                type="button"
                                className="planner-preview-chip"
                                onClick={() => {
                                    const l = lessonPreview.lesson
                                    setLessonPreview(null)
                                    openEditor({
                                        title: `Підготовка: ${l.group_name}`,
                                        kind: 'task',
                                        date: DateTime.fromISO(l.date).minus({ days: 1 }).toISODate(),
                                    })
                                }}
                            >
                                + Підготовка
                            </button>
                            <button
                                type="button"
                                className="planner-preview-chip"
                                onClick={() => {
                                    setLessonPreview(null)
                                    navigate('/parents-report?tab=schedule')
                                }}
                            >
                                Звіт
                            </button>
                            {lessonPreview.lesson.telegram_group_id && (
                                <button
                                    type="button"
                                    className="planner-preview-chip"
                                    onClick={() => {
                                        const gid = lessonPreview.lesson.telegram_group_id
                                        setLessonPreview(null)
                                        navigate(`/messages?group_id=${gid}`)
                                    }}
                                >
                                    Написати
                                </button>
                            )}
                        </div>
                    </div>
                </div>
            </section>
        )}

        {previewItem && (
            <PlannerEventPreview
                item={previewItem}
                anchor={preview.anchor}
                color={eventColor(previewItem)}
                busy={contextBusy}
                onEdit={event => { const anchor = anchorFromElement(event.currentTarget); closePreview(); openEditor(previewItem, anchor) }}
                onDelete={() => deleteFromContext(previewItem)}
                onMore={event => { const box = event.currentTarget.getBoundingClientRect(); setContextMenu({ itemId: previewItem.occurrence_id || previewItem.id, x: box.left, y: box.bottom + 6 }); closePreview() }}
                onToggleDone={toggleTaskDoneFromPreview}
                onMoveTomorrow={moveItemTomorrowFromPreview}
                onClose={closePreview}
            />
        )}
        {contextItem && (
            <PlannerEventMenu
                item={contextItem}
                x={contextMenu.x}
                y={contextMenu.y}
                busy={contextBusy}
                onColor={color => updateEventColor(contextItem, color)}
                onDelete={() => deleteFromContext(contextItem)}
                onClose={closeContextMenu}
            />
        )}
        {editor && (
            <PlannerEditor
                key={editor.id || 'new'}
                item={editor}
                anchor={editorAnchor}
                initialGoogleStatus={googleStatus}
                initialReminderSettings={reminderSettings}
                onClose={() => setEditor(null)}
                onChanged={changed}
            />
        )}
    </div>
}
