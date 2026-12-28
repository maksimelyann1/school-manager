import { useEffect, useMemo, useRef, useState } from 'react'
import { TimePicker } from './FormControls'
import GroupAvatar from './GroupAvatar'
import { useToast } from './ToastProvider'
import { useApi } from '../hooks/useApi'
import { getSearchVariations } from '../utils/search'
import { stripTelegramFormatting } from '../utils/telegramFormatting'

const MEDIA_LABELS = {
    photo: 'Фото',
    video: 'Відео',
    document: 'Файл',
    sticker: 'Наліпка',
    audio: 'Аудіо',
    media: 'Медіа',
}

const getLocalTodayIso = () => {
    const now = new Date()
    const y = now.getFullYear()
    const m = String(now.getMonth() + 1).padStart(2, '0')
    const d = String(now.getDate()).padStart(2, '0')
    return `${y}-${m}-${d}`
}

const splitIsoDateTime = (isoStr) => {
    const raw = String(isoStr || '')
    const match = raw.match(/^(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2})/)
    if (match) return { date: match[1], time: match[2] }
    const dt = new Date(raw)
    if (Number.isNaN(dt.getTime())) return { date: getLocalTodayIso(), time: '12:00' }
    const y = dt.getFullYear()
    const m = String(dt.getMonth() + 1).padStart(2, '0')
    const d = String(dt.getDate()).padStart(2, '0')
    const hh = String(dt.getHours()).padStart(2, '0')
    const mm = String(dt.getMinutes()).padStart(2, '0')
    return { date: `${y}-${m}-${d}`, time: `${hh}:${mm}` }
}

const formatScheduledDate = (isoStr) => {
    if (!isoStr) return '—'
    const dt = new Date(isoStr)
    if (Number.isNaN(dt.getTime())) return isoStr
    return dt.toLocaleString('uk-UA', {
        day: '2-digit',
        month: '2-digit',
        year: 'numeric',
        hour: '2-digit',
        minute: '2-digit',
    })
}

export default function TelegramScheduledPanel({ categories = [], activeCategoryId = null, refreshToken = 0 }) {
    const apiClient = useApi()
    const { showToast } = useToast()

    const [expanded, setExpanded] = useState(false)
    const [loading, setLoading] = useState(false)
    const [loadedOnce, setLoadedOnce] = useState(false)
    const [connected, setConnected] = useState(true)
    const [items, setItems] = useState([])
    const [checkedGroups, setCheckedGroups] = useState(0)
    const [partial, setPartial] = useState(false)
    const [searchQuery, setSearchQuery] = useState('')
    const [scopeCategoryId, setScopeCategoryId] = useState('all')

    // Стан модального вікна перегляду / перенесення часу / видалення
    const [selectedItem, setSelectedItem] = useState(null)
    const [editDate, setEditDate] = useState('')
    const [editTime, setEditTime] = useState('12:00')
    const [editText, setEditText] = useState('')
    const [savingEdit, setSavingEdit] = useState(false)
    const [confirmDelete, setConfirmDelete] = useState(false)
    const [inlineDeleteKey, setInlineDeleteKey] = useState('')
    const [busyDeleteKey, setBusyDeleteKey] = useState('')
    const dateInputRef = useRef(null)

    const fetchScheduled = async (categoryOverride) => {
        setLoading(true)
        try {
            const cat = categoryOverride !== undefined ? categoryOverride : scopeCategoryId
            const params = new URLSearchParams()
            if (cat !== 'all') {
                params.set('category_id', String(cat))
            }
            const qs = params.toString()
            const data = await apiClient.get(`/messages/scheduled${qs ? `?${qs}` : ''}`, { toast: false })
            setConnected(Boolean(data.connected))
            setItems(Array.isArray(data.items) ? data.items : [])
            setCheckedGroups(Number(data.checked_groups || 0))
            setPartial(Boolean(data.partial))
            setLoadedOnce(true)
        } catch (error) {
            showToast({ type: 'error', text: error.message || 'Не вдалося завантажити відкладені з Telegram' })
        } finally {
            setLoading(false)
        }
    }

    // При розгортанні панелі завантажуємо список автоматично вперше
    useEffect(() => {
        if (expanded && !loadedOnce && !loading) {
            fetchScheduled()
        }
    }, [expanded])

    // Після відправки нового відкладеного повідомлення оновлюємо список, якщо панель відкрита
    useEffect(() => {
        if (refreshToken > 0 && expanded) {
            fetchScheduled()
        }
    }, [refreshToken])

    // Підхоплюємо Esc для закриття модалки
    useEffect(() => {
        if (!selectedItem) return undefined
        const onKeyDown = (event) => {
            if (event.key === 'Escape' && !savingEdit) {
                if (confirmDelete) {
                    setConfirmDelete(false)
                } else {
                    setSelectedItem(null)
                }
            }
        }
        window.addEventListener('keydown', onKeyDown)
        return () => window.removeEventListener('keydown', onKeyDown)
    }, [selectedItem, savingEdit, confirmDelete])

    const filteredItems = useMemo(() => {
        const q = searchQuery.trim()
        if (!q) return items
        const variations = getSearchVariations(q)
        return items.filter((item) => {
            const haystack = `${item.group_name || ''} ${item.text || ''}`.toLowerCase()
            return variations.some((v) => haystack.includes(v))
        })
    }, [items, searchQuery])

    const openItemModal = (item) => {
        const parts = splitIsoDateTime(item.date)
        setSelectedItem(item)
        setEditDate(parts.date)
        setEditTime(parts.time)
        setEditText(item.text || '')
        setConfirmDelete(false)
    }

    const handleSaveChanges = async () => {
        if (!selectedItem) return
        if (!editDate || !editTime) {
            showToast({ type: 'warning', text: 'Вкажіть нову дату та час' })
            return
        }
        const targetDt = new Date(`${editDate}T${editTime}:00`)
        if (Number.isNaN(targetDt.getTime()) || targetDt.getTime() < Date.now() + 30000) {
            showToast({ type: 'warning', text: 'Оберіть дату та час у майбутньому (мінімум через 1 хвилину)' })
            return
        }

        setSavingEdit(true)
        try {
            const canEditText = selectedItem.media_type !== 'sticker'
            const payload = {
                schedule_date: `${editDate}T${editTime}`,
                ...(canEditText && editText !== (selectedItem.text || '') ? { text: editText } : {}),
            }
            const res = await apiClient.put(
                `/messages/scheduled/${selectedItem.group_id}/${selectedItem.message_id}`,
                payload,
                { toast: false }
            )
            setItems((prev) => prev
                .map((entry) => (
                    entry.group_id === selectedItem.group_id && entry.message_id === selectedItem.message_id
                        ? {
                            ...entry,
                            date: res.date || `${editDate}T${editTime}`,
                            timestamp: res.timestamp || Math.floor(targetDt.getTime() / 1000),
                            text: canEditText ? editText : entry.text,
                        }
                        : entry
                ))
                .sort((a, b) => (a.timestamp || 0) - (b.timestamp || 0)))
            showToast({ type: 'success', text: res.message || 'Відкладене повідомлення оновлено' })
            setSelectedItem(null)
        } catch (error) {
            showToast({ type: 'error', text: error.message || 'Не вдалося оновити відкладене повідомлення' })
        } finally {
            setSavingEdit(false)
        }
    }

    const handleDeleteItem = async (item) => {
        const key = `${item.group_id}:${item.message_id}`
        setBusyDeleteKey(key)
        setSavingEdit(true)
        try {
            await apiClient.delete(`/messages/scheduled/${item.group_id}/${item.message_id}`, { toast: false })
            setItems((prev) => prev.filter(
                (entry) => !(entry.group_id === item.group_id && entry.message_id === item.message_id)
            ))
            setInlineDeleteKey('')
            setConfirmDelete(false)
            if (selectedItem && selectedItem.group_id === item.group_id && selectedItem.message_id === item.message_id) {
                setSelectedItem(null)
            }
            showToast({ type: 'success', text: 'Відкладене повідомлення видалено з Telegram' })
        } catch (error) {
            showToast({ type: 'error', text: error.message || 'Не вдалося видалити повідомлення' })
        } finally {
            setBusyDeleteKey('')
            setSavingEdit(false)
        }
    }

    const openDatePicker = () => {
        const input = dateInputRef.current
        if (!input) return
        try {
            if (typeof input.showPicker === 'function') {
                input.showPicker()
                return
            }
        } catch (_) {}
        input.focus()
        input.click()
    }

    return (
        <div className="card scheduled-telegram-card" style={{ marginTop: '20px' }}>
            <div
                className="scheduled-telegram-header"
                onClick={() => setExpanded((prev) => !prev)}
                role="button"
                tabIndex={0}
                onKeyDown={(event) => {
                    if (event.key === 'Enter' || event.key === ' ') {
                        event.preventDefault()
                        setExpanded((prev) => !prev)
                    }
                }}
            >
                <div className="scheduled-telegram-title-wrap">
                    <span className="scheduled-telegram-arrow">{expanded ? '▼' : '▶'}</span>
                    <h3 className="card-title" style={{ margin: 0 }}>
                        Відкладені в Telegram
                    </h3>
                    {loadedOnce && (
                        <span className="badge" style={{ background: 'rgba(14,165,233,0.16)', color: '#7dd3fc' }}>
                            {items.length}
                        </span>
                    )}
                </div>

                <div
                    className="scheduled-telegram-head-actions"
                    onClick={(event) => event.stopPropagation()}
                >
                    {expanded && (
                        <button
                            type="button"
                            className="btn btn-secondary btn-sm"
                            onClick={() => fetchScheduled()}
                            disabled={loading}
                        >
                            {loading ? 'Оновлюю…' : '↻ Оновити з Telegram'}
                        </button>
                    )}
                </div>
            </div>

            {expanded && (
                <div className="scheduled-telegram-body">
                    <div className="scheduled-telegram-filters">
                        <input
                            type="text"
                            className="form-input scheduled-search-input"
                            placeholder="Пошук по групі або тексту…"
                            value={searchQuery}
                            onChange={(event) => setSearchQuery(event.target.value)}
                        />
                        <div className="scheduled-category-chips">
                            <button
                                type="button"
                                className={`scheduled-cat-chip ${scopeCategoryId === 'all' ? 'active' : ''}`}
                                onClick={() => {
                                    setScopeCategoryId('all')
                                    fetchScheduled('all')
                                }}
                                disabled={loading}
                            >
                                Усі групи
                            </button>
                            {categories.map((cat) => (
                                <button
                                    key={cat.id}
                                    type="button"
                                    className={`scheduled-cat-chip ${String(scopeCategoryId) === String(cat.id) ? 'active' : ''}`}
                                    onClick={() => {
                                        setScopeCategoryId(String(cat.id))
                                        fetchScheduled(String(cat.id))
                                    }}
                                    disabled={loading}
                                >
                                    {cat.name}
                                </button>
                            ))}
                        </div>
                    </div>

                    {partial && (
                        <div className="alert alert-warning" style={{ marginBottom: '12px', fontSize: '0.84rem' }}>
                            Telegram тимчасово обмежив швидкість запитів — показана частина груп. Оберіть конкретну категорію вище для миттєвої перевірки.
                        </div>
                    )}

                    {!connected ? (
                        <div className="empty-state" style={{ padding: '24px 16px' }}>
                            <p style={{ margin: 0, color: 'var(--text-secondary)' }}>
                                Telegram не підключено. Авторизуйтесь у Налаштуваннях, щоб переглядати відкладені повідомлення.
                            </p>
                        </div>
                    ) : loading && !loadedOnce ? (
                        <div className="loader" style={{ padding: '24px' }}>
                            <div className="spinner" />
                        </div>
                    ) : filteredItems.length === 0 ? (
                        <div className="empty-state" style={{ padding: '24px 16px' }}>
                            <p style={{ margin: 0, color: 'var(--text-secondary)' }}>
                                {items.length === 0
                                    ? `У перевірених групах (${checkedGroups}) немає відкладених повідомлень Telegram.`
                                    : 'За вашим пошуком відкладених повідомлень не знайдено.'}
                            </p>
                        </div>
                    ) : (
                        <div className="scheduled-telegram-list">
                            {filteredItems.map((item) => {
                                const key = `${item.group_id}:${item.message_id}`
                                const isConfirmingInline = inlineDeleteKey === key
                                const isDeleting = busyDeleteKey === key
                                return (
                                    <div key={key} className="scheduled-telegram-item">
                                        <div
                                            className="scheduled-telegram-item-main"
                                            onClick={() => openItemModal(item)}
                                            role="button"
                                            tabIndex={0}
                                            onKeyDown={(event) => {
                                                if (event.key === 'Enter' || event.key === ' ') {
                                                    event.preventDefault()
                                                    openItemModal(item)
                                                }
                                            }}
                                        >
                                            <div className="scheduled-telegram-item-top">
                                                <span className="scheduled-time-badge">
                                                    {formatScheduledDate(item.date)}
                                                </span>
                                                <span className="group-name-with-avatar">
                                                    <GroupAvatar groupId={item.group_id} name={item.group_name} size={22} />
                                                    <strong className="scheduled-group-name">{item.group_name}</strong>
                                                </span>
                                                {item.auto_message_id && (
                                                    <span className="scheduled-source-tag auto">Авторозсилка</span>
                                                )}
                                                {item.has_media && (
                                                    <span className="scheduled-source-tag media">
                                                        {MEDIA_LABELS[item.media_type] || 'Медіа'}
                                                    </span>
                                                )}
                                            </div>
                                            <div className="scheduled-item-preview">
                                                {item.text?.trim()
                                                    ? stripTelegramFormatting(item.text)
                                                    : <span style={{ fontStyle: 'italic' }}>Без тексту ({MEDIA_LABELS[item.media_type] || 'вкладення'})</span>}
                                            </div>
                                        </div>

                                        <div className="scheduled-telegram-item-actions">
                                            {isConfirmingInline ? (
                                                <>
                                                    <button
                                                        type="button"
                                                        className="btn btn-secondary btn-sm"
                                                        onClick={() => setInlineDeleteKey('')}
                                                        disabled={isDeleting}
                                                    >
                                                        Ні
                                                    </button>
                                                    <button
                                                        type="button"
                                                        className="btn btn-sm broadcast-btn-danger-solid"
                                                        onClick={() => handleDeleteItem(item)}
                                                        disabled={isDeleting}
                                                    >
                                                        {isDeleting ? '…' : 'Видалити'}
                                                    </button>
                                                </>
                                            ) : (
                                                <>
                                                    <button
                                                        type="button"
                                                        className="btn btn-secondary btn-sm"
                                                        onClick={() => openItemModal(item)}
                                                    >
                                                        Змінити час
                                                    </button>
                                                    <button
                                                        type="button"
                                                        className="btn btn-sm broadcast-btn-ghost broadcast-btn-danger-ghost"
                                                        onClick={() => setInlineDeleteKey(key)}
                                                        title="Видалити з відкладених Telegram"
                                                    >
                                                        Видалити
                                                    </button>
                                                </>
                                            )}
                                        </div>
                                    </div>
                                )
                            })}
                        </div>
                    )}
                </div>
            )}

            {/* Модальне вікно перегляду й перенесення відкладеного повідомлення Telegram */}
            {selectedItem && (
                <div className="modal-overlay" onClick={() => !savingEdit && setSelectedItem(null)}>
                    <div
                        className="modal broadcast-detail-modal"
                        role="dialog"
                        aria-modal="true"
                        onClick={(event) => event.stopPropagation()}
                    >
                        <div className="broadcast-modal-header">
                            <div className="broadcast-modal-heading-col">
                                <h3 className="broadcast-modal-title">{selectedItem.group_name}</h3>
                                <div className="broadcast-modal-status-row">
                                    <span className="broadcast-pill broadcast-pill-telegram">
                                        Відкладене в Telegram
                                    </span>
                                    {selectedItem.auto_message_id && (
                                        <span className="broadcast-pill broadcast-pill-active">
                                            Авторозсилка
                                        </span>
                                    )}
                                    {selectedItem.has_media && (
                                        <span className="scheduled-source-tag media">
                                            {MEDIA_LABELS[selectedItem.media_type] || 'Медіа'}
                                        </span>
                                    )}
                                </div>
                            </div>
                            <button
                                type="button"
                                className="broadcast-modal-close"
                                onClick={() => !savingEdit && setSelectedItem(null)}
                                aria-label="Закрити вікно"
                            >
                                <svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" aria-hidden="true">
                                    <path d="M18 6 6 18M6 6l12 12" />
                                </svg>
                            </button>
                        </div>

                        <div className="scheduled-modal-grid">
                            <label className="form-group" style={{ marginBottom: 0 }}>
                                <span className="form-label">Дата відправки</span>
                                <span className="parents-date-input" style={{ width: '100%' }}>
                                    <input
                                        ref={dateInputRef}
                                        type="date"
                                        className="form-input"
                                        value={editDate}
                                        min={getLocalTodayIso()}
                                        onChange={(event) => setEditDate(event.target.value)}
                                        disabled={savingEdit}
                                    />
                                    <button
                                        type="button"
                                        className="parents-date-picker-button"
                                        onClick={openDatePicker}
                                        disabled={savingEdit}
                                        aria-label="Відкрити календар"
                                    >
                                        <svg viewBox="0 0 24 24" aria-hidden="true">
                                            <rect x="3.5" y="5" width="17" height="15.5" rx="2.5" />
                                            <path d="M7.5 3.5v4M16.5 3.5v4M3.5 10h17" />
                                        </svg>
                                    </button>
                                </span>
                            </label>
                            <label className="form-group" style={{ marginBottom: 0 }}>
                                <span className="form-label">Час відправки</span>
                                <TimePicker
                                    value={editTime}
                                    onChange={setEditTime}
                                    disabled={savingEdit}
                                    ariaLabel="Час відкладеного повідомлення"
                                />
                            </label>
                        </div>

                        {selectedItem.media_type !== 'sticker' && (
                            <div className="form-group" style={{ marginTop: '14px', marginBottom: 0 }}>
                                <label className="form-label">
                                    {selectedItem.has_media ? 'Підпис до медіа' : 'Текст повідомлення'}
                                </label>
                                <textarea
                                    className="form-textarea"
                                    rows={6}
                                    value={editText}
                                    onChange={(event) => setEditText(event.target.value)}
                                    disabled={savingEdit}
                                    placeholder="Текст повідомлення..."
                                />
                            </div>
                        )}

                        <div className="broadcast-modal-footer">
                            {confirmDelete ? (
                                <div className="broadcast-confirm-bar broadcast-confirm-danger">
                                    <span className="broadcast-confirm-text">
                                        Видалити це відкладене повідомлення з Telegram?
                                    </span>
                                    <div className="broadcast-modal-actions-right">
                                        <button
                                            type="button"
                                            className="btn btn-secondary"
                                            onClick={() => setConfirmDelete(false)}
                                            disabled={savingEdit}
                                        >
                                            Скасувати
                                        </button>
                                        <button
                                            type="button"
                                            className="btn broadcast-btn-danger-solid"
                                            onClick={() => handleDeleteItem(selectedItem)}
                                            disabled={savingEdit}
                                        >
                                            {savingEdit ? 'Видаляю…' : 'Так, видалити'}
                                        </button>
                                    </div>
                                </div>
                            ) : (
                                <>
                                    <button
                                        type="button"
                                        className="btn broadcast-btn-ghost broadcast-btn-danger-ghost"
                                        onClick={() => setConfirmDelete(true)}
                                        disabled={savingEdit}
                                    >
                                        Видалити з Telegram
                                    </button>
                                    <div className="broadcast-modal-actions-right">
                                        <button
                                            type="button"
                                            className="btn btn-secondary"
                                            onClick={() => setSelectedItem(null)}
                                            disabled={savingEdit}
                                        >
                                            Скасувати
                                        </button>
                                        <button
                                            type="button"
                                            className="btn btn-primary"
                                            onClick={handleSaveChanges}
                                            disabled={savingEdit}
                                        >
                                            {savingEdit ? 'Зберігаю…' : 'Зберегти зміни'}
                                        </button>
                                    </div>
                                </>
                            )}
                        </div>
                    </div>
                </div>
            )}
        </div>
    )
}
