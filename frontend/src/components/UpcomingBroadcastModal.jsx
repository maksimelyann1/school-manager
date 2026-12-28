import { useEffect, useRef, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import FilePreviewChip from './FilePreviewChip'
import { AppSelect, NumberStepper, TimePicker } from './FormControls'
import GroupAvatar from './GroupAvatar'
import MessageComposer from './MessageComposer'
import StickerPreview from './StickerPreview'
import { useToast } from './ToastProvider'
import { useApi } from '../hooks/useApi'
import { useClipboardFiles } from '../hooks/useClipboardFiles'
import { useDragDropFiles } from '../hooks/useDragDropFiles'
import { clearDraft, readDraft, writeDraft } from '../utils/draftStorage'
import { getFileName, getFileType, isServerFile, stickerKey, toServerFile, writeClipboardTextSafely } from '../utils/fileInputs'
import { stripTelegramFormatting } from '../utils/telegramFormatting'

const broadcastDraftKey = (id) => `broadcast_modal_${id}`

// Варіанти днів тижня для редагування розкладу розсилки
const DAY_OPTIONS = [
    { value: 'daily', label: 'Щодня' },
    { value: 'mon', label: 'Понеділок' },
    { value: 'tue', label: 'Вівторок' },
    { value: 'wed', label: 'Середа' },
    { value: 'thu', label: 'Четвер' },
    { value: 'fri', label: "П'ятниця" },
    { value: 'sat', label: 'Субота' },
    { value: 'sun', label: 'Неділя' },
]

// Приводить збережену назву дня з БД до значення випадаючого списку
const normalizeDayValue = (rawDay) => {
    const day = String(rawDay || '').trim().toLowerCase()
    if (day === 'щоденно' || day === 'щодня') return 'daily'
    const match = DAY_OPTIONS.find((opt) => opt.value === day || opt.label.toLowerCase() === day)
    return match ? match.value : 'mon'
}

const getDayLabel = (rawDay) => {
    const day = String(rawDay || '').trim().toLowerCase()
    if (day === 'щоденно' || day === 'щодня') return 'Щодня'
    const match = DAY_OPTIONS.find((opt) => opt.value === day || opt.label.toLowerCase() === day)
    return match ? match.label : rawDay || '—'
}

const formatShortDateTime = (isoString) => {
    if (!isoString) return '—'
    const parsed = new Date(isoString)
    if (Number.isNaN(parsed.getTime())) return isoString
    return parsed.toLocaleString('uk-UA', {
        day: '2-digit',
        month: '2-digit',
        hour: '2-digit',
        minute: '2-digit',
    })
}

// Набір легких SVG-іконок в єдиному стилі інтерфейсу
function CloseIcon() {
    return (
        <svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" aria-hidden="true">
            <path d="M18 6 6 18M6 6l12 12" />
        </svg>
    )
}

function CopyIcon() {
    return (
        <svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
            <rect x="9" y="9" width="13" height="13" rx="2" />
            <path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1" />
        </svg>
    )
}

function CheckIcon() {
    return (
        <svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" strokeWidth="2.4" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
            <path d="M20 6 9 17l-5-5" />
        </svg>
    )
}

function PauseIcon() {
    return (
        <svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" aria-hidden="true">
            <rect x="6" y="4" width="4" height="16" rx="1" />
            <rect x="14" y="4" width="4" height="16" rx="1" />
        </svg>
    )
}

function PlayIcon() {
    return (
        <svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" strokeWidth="2" strokeLinejoin="round" aria-hidden="true">
            <polygon points="6 4 20 12 6 20 6 4" />
        </svg>
    )
}

function TrashIcon() {
    return (
        <svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
            <path d="M3 6h18" />
            <path d="M8 6V4h8v2" />
            <path d="M19 6l-1 14H6L5 6" />
        </svg>
    )
}

function SendIcon() {
    return (
        <svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
            <path d="M22 2 11 13" />
            <polygon points="22 2 15 22 11 13 2 9 22 2" />
        </svg>
    )
}

function EditIcon() {
    return (
        <svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
            <path d="M12 20h9" />
            <path d="M16.5 3.5a2.12 2.12 0 1 1 3 3L7 19l-4 1 1-4Z" />
        </svg>
    )
}

function ExternalLinkIcon() {
    return (
        <svg viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
            <path d="M7 17 17 7" />
            <path d="M8 7h9v9" />
        </svg>
    )
}

export default function UpcomingBroadcastModal({ item, onClose, onChanged }) {
    const navigate = useNavigate()
    const apiClient = useApi()
    const { showToast } = useToast()

    const [details, setDetails] = useState(null)
    const [loadingDetails, setLoadingDetails] = useState(true)
    const [isEditing, setIsEditing] = useState(false)
    // Вбудоване підтвердження ('send-now' або 'delete') замість системного window.confirm
    const [confirmAction, setConfirmAction] = useState('')
    const [busyAction, setBusyAction] = useState('')
    const [copied, setCopied] = useState(false)
    const [draftRestored, setDraftRestored] = useState(false)
    const [editExistingFiles, setEditExistingFiles] = useState([])
    const [editNewFiles, setEditNewFiles] = useState([])
    const [editStickers, setEditStickers] = useState([])
    const copyTimeoutRef = useRef(null)
    const editTextareaRef = useRef(null)
    const editFileInputRef = useRef(null)
    const editDropZoneRef = useRef(null)
    const [draft, setDraft] = useState({
        message: item?.message || '',
        send_day: 'mon',
        send_time: '18:00',
        repeat_count: 1,
    })

    const appendEditFiles = (filesToAdd) => {
        const usable = Array.from(filesToAdd || []).filter(Boolean)
        if (usable.length > 0) {
            setEditNewFiles((prev) => [...prev, ...usable])
        }
    }

    const importEditRemoteFile = async (url, filename = '') => {
        const data = await apiClient.post('/messages/import-url', { url, filename }, { toast: false })
        appendEditFiles([toServerFile(data, 'import')])
        showToast({ type: 'success', text: `Файл додано: ${data.filename}` })
    }

    const { addFilesFromClipboardData, pasteFromClipboard } = useClipboardFiles({
        appendFiles: appendEditFiles,
        importRemoteFile: importEditRemoteFile,
        showToast,
        includeText: true,
        useDesktopClipboard: true,
        hintText: 'Буфер обміну порожній або не містить тексту чи підтримуваних файлів.',
        blockedText: 'Доступ до буфера заблоковано. Спробуйте Ctrl+V у полі тексту.',
    })

    const { isDragging, setIsDragging, dragHandlers } = useDragDropFiles({
        dropZoneRef: editDropZoneRef,
        appendFiles: appendEditFiles,
        importRemoteFile: importEditRemoteFile,
        showToast,
        errorText: 'Не вдалося додати файл з браузера',
    })

    const handleEditFileSelect = (event) => {
        appendEditFiles(event.target.files)
        event.target.value = ''
    }

    const handleEditPaste = async (event) => {
        try {
            const handled = await addFilesFromClipboardData(event.clipboardData, () => event.preventDefault())
            if (handled) return
        } catch (error) {
            event.preventDefault()
            showToast({ type: 'error', text: error.message || 'Не вдалося вставити файл з буфера' })
        }
    }

    const addEditSticker = (sticker) => {
        const key = stickerKey(sticker)
        if (!key) return
        setEditStickers((prev) => {
            if (prev.some((s) => stickerKey(s) === key)) return prev
            if (prev.length >= 12) {
                showToast({ type: 'warning', text: 'Можна додати до 12 наліпок в одне автоповідомлення.' })
                return prev
            }
            return [...prev, sticker]
        })
    }

    const removeEditSticker = (sticker) => {
        const key = stickerKey(sticker)
        setEditStickers((prev) => prev.filter((s) => stickerKey(s) !== key))
    }

    // Завантажуємо повні деталі автоповідомлення (розклад, файли, наліпки, статус у Telegram)
    useEffect(() => {
        if (!item?.id) return undefined
        let cancelled = false
        setLoadingDetails(true)
        setDetails(null)
        setIsEditing(false)
        setConfirmAction('')
        setCopied(false)

        const loadDetails = async () => {
            try {
                const data = await apiClient.get(`/auto-messages/${item.id}`, { toast: false })
                if (cancelled) return
                setDetails(data)
                setDraft({
                    message: data.message || '',
                    send_day: normalizeDayValue(data.send_day),
                    send_time: data.send_time || '18:00',
                    repeat_count: data.repeat_count ?? 1,
                })
            } catch (error) {
                if (!cancelled) {
                    showToast({ type: 'error', text: error.message || 'Не вдалося завантажити деталі розсилки' })
                }
            } finally {
                if (!cancelled) setLoadingDetails(false)
            }
        }

        loadDetails()
        return () => { cancelled = true }
    }, [item?.id])

    useEffect(() => () => {
        if (copyTimeoutRef.current) clearTimeout(copyTimeoutRef.current)
    }, [])

    // Автозбереження чернетки під час редагування, щоб не втратити текст при випадковому закритті
    useEffect(() => {
        if (!isEditing || !item?.id || !details) return undefined
        const key = broadcastDraftKey(item.id)
        const timer = setTimeout(() => {
            const unchanged = (
                draft.message === (details.message || '')
                && draft.send_day === normalizeDayValue(details.send_day)
                && draft.send_time === (details.send_time || '18:00')
                && Number(draft.repeat_count ?? 1) === Number(details.repeat_count ?? 1)
            )
            if (unchanged) {
                clearDraft(key)
            } else {
                writeDraft(key, draft)
            }
        }, 300)
        return () => clearTimeout(timer)
    }, [isEditing, item?.id, details, draft])

    // Покрокове закриття по Escape: підтвердження -> редагування -> закриття вікна
    useEffect(() => {
        if (!item) return undefined
        const onKeyDown = (event) => {
            if (event.key === 'Escape' && !busyAction) {
                if (confirmAction) {
                    setConfirmAction('')
                } else if (isEditing) {
                    setIsEditing(false)
                } else {
                    onClose?.()
                }
            }
        }
        window.addEventListener('keydown', onKeyDown)
        return () => window.removeEventListener('keydown', onKeyDown)
    }, [item, busyAction, confirmAction, isEditing, onClose])

    if (!item) return null

    const displayMessage = details ? (details.message || '') : (item.message || '')
    const plainDisplayMessage = stripTelegramFormatting(displayMessage)
    const displayGroupId = details?.group_id || details?.group?.id || item.group_id || null
    const displayGroupName = details?.group?.name || item.group_name || 'Група'
    const files = details?.files || []
    const stickers = details?.stickers || []
    const isActive = details ? Boolean(details.is_active) : true
    const hasAttachments = files.length > 0 || stickers.length > 0

    const copyText = async () => {
        if (!displayMessage.trim()) return
        const ok = await writeClipboardTextSafely(displayMessage)
        if (ok) {
            setCopied(true)
            if (copyTimeoutRef.current) clearTimeout(copyTimeoutRef.current)
            copyTimeoutRef.current = setTimeout(() => setCopied(false), 1800)
            showToast({ type: 'success', text: 'Текст розсилки скопійовано' })
        } else {
            showToast({ type: 'warning', text: 'Не вдалося скопіювати текст у буфер обміну' })
        }
    }

    const startEditing = () => {
        if (loadingDetails || busyAction) return
        setConfirmAction('')
        const baseDraft = {
            message: details?.message ?? item.message ?? '',
            send_day: normalizeDayValue(details?.send_day),
            send_time: details?.send_time || '18:00',
            repeat_count: details?.repeat_count ?? 1,
        }
        const savedDraft = item?.id ? readDraft(broadcastDraftKey(item.id)) : null
        if (savedDraft && (
            savedDraft.message !== baseDraft.message
            || savedDraft.send_day !== baseDraft.send_day
            || savedDraft.send_time !== baseDraft.send_time
            || Number(savedDraft.repeat_count ?? 1) !== Number(baseDraft.repeat_count ?? 1)
        )) {
            setDraft({ ...baseDraft, ...savedDraft })
            setDraftRestored(true)
        } else {
            setDraft(baseDraft)
            setDraftRestored(false)
        }
        setEditExistingFiles(details?.files || [])
        setEditNewFiles([])
        setEditStickers(details?.stickers || [])
        setIsDragging(false)
        setIsEditing(true)
    }

    const cancelEditing = () => {
        if (item?.id) clearDraft(broadcastDraftKey(item.id))
        setDraftRestored(false)
        setIsEditing(false)
    }

    const handleSave = async () => {
        const trimmed = (draft.message || '').trim()
        const hasAnyEditAttachments = editExistingFiles.length > 0 || editNewFiles.length > 0 || editStickers.length > 0
        if (!trimmed && !hasAnyEditAttachments) {
            showToast({ type: 'warning', text: 'Додайте текст, файл або наліпку' })
            return
        }
        setBusyAction('save')
        try {
            const payload = new FormData()
            const localFiles = editNewFiles.filter((file) => !isServerFile(file))
            const storedFiles = editNewFiles
                .filter(isServerFile)
                .map((file) => ({
                    storage: file.storage,
                    stored_filename: file.stored_filename,
                    filename: getFileName(file),
                    type: getFileType(file),
                    size: file.size || 0,
                }))

            payload.append('message', draft.message)
            payload.append('send_day', draft.send_day)
            payload.append('send_time', draft.send_time)
            payload.append('repeat_count', String(Number(draft.repeat_count ?? 1)))
            payload.append('keep_file_ids', JSON.stringify(editExistingFiles.map((file) => file.id)))
            payload.append('stored_files', JSON.stringify(storedFiles))
            payload.append('stickers', JSON.stringify(editStickers.map((sticker) => ({
                file_id: sticker.file_id,
                document_id: sticker.document_id || sticker.id,
                id: sticker.id,
                emoji: sticker.emoji,
                mime_type: sticker.mime_type,
                pack_short_name: sticker.pack_short_name,
                thumb_url: sticker.thumb_url,
                animation_url: sticker.animation_url,
                preview_url: sticker.preview_url,
                is_animated: sticker.is_animated,
                is_video: sticker.is_video,
                file_name: sticker.file_name,
            }))))
            localFiles.forEach((file) => payload.append('files', file))

            const updated = await apiClient.form(
                `/auto-messages/${item.id}`,
                payload,
                'PUT',
                { toast: false }
            )
            if (item?.id) clearDraft(broadcastDraftKey(item.id))
            setDraftRestored(false)
            setDetails(updated)
            setIsEditing(false)
            showToast({ type: 'success', text: 'Розсилку оновлено та синхронізовано' })
            await onChanged?.()
        } catch (error) {
            showToast({ type: 'error', text: error.message || 'Не вдалося зберегти зміни' })
        } finally {
            setBusyAction('')
        }
    }

    const handleToggleActive = async () => {
        setConfirmAction('')
        setBusyAction('toggle')
        try {
            const res = await apiClient.request('PUT', `/auto-messages/${item.id}/toggle`, undefined, { toast: false })
            setDetails((prev) => (prev ? { ...prev, is_active: res.is_active } : prev))
            showToast({
                type: 'success',
                text: res.is_active ? 'Розсилку знову увімкнено' : 'Розсилку поставлено на паузу',
            })
            await onChanged?.()
            if (!res.is_active) {
                onClose?.()
            }
        } catch (error) {
            showToast({ type: 'error', text: error.message || 'Не вдалося змінити статус розсилки' })
        } finally {
            setBusyAction('')
        }
    }

    const handleSendNow = async () => {
        setBusyAction('send-now')
        try {
            const res = await apiClient.post(`/auto-messages/${item.id}/send-now`, {}, { toast: false })
            setConfirmAction('')
            showToast({ type: 'success', text: res.message || 'Повідомлення відправлено!' })
        } catch (error) {
            showToast({ type: 'error', text: error.message || 'Не вдалося відправити повідомлення' })
        } finally {
            setBusyAction('')
        }
    }

    const handleDelete = async () => {
        setBusyAction('delete')
        try {
            await apiClient.delete(`/auto-messages/${item.id}`, { toast: false })
            showToast({ type: 'success', text: 'Розсилку видалено' })
            await onChanged?.()
            onClose?.()
        } catch (error) {
            showToast({ type: 'error', text: error.message || 'Не вдалося видалити розсилку' })
        } finally {
            setBusyAction('')
        }
    }

    const openInSchedule = () => {
        onClose?.()
        navigate(`/auto-messages?message_id=${item.id}`)
    }

    // Швидке збереження по Ctrl+Enter у режимі редагування
    const handleEditKeyDown = (event) => {
        if ((event.ctrlKey || event.metaKey) && event.key === 'Enter' && !busyAction) {
            event.preventDefault()
            handleSave()
        }
    }

    const repeatSummary = details
        ? (details.repeat_count > 0
            ? `${details.sent_count || 0} з ${details.repeat_count}`
            : `Безліміт (${details.sent_count || 0})`)
        : '—'

    return (
        <div className="modal-overlay" onClick={() => !busyAction && onClose?.()}>
            <div
                className="modal broadcast-detail-modal"
                role="dialog"
                aria-modal="true"
                aria-labelledby="broadcast-modal-heading"
                onClick={(event) => event.stopPropagation()}
            >
                {/* Верхня шапка: назва й статуси зліва, кнопка закриття чітко у правому верхньому кутку */}
                <div className="broadcast-modal-header">
                    <div className="broadcast-modal-heading-col">
                        <h3 id="broadcast-modal-heading" className="broadcast-modal-title group-name-with-avatar">
                            <GroupAvatar groupId={displayGroupId} name={displayGroupName} size={30} />
                            <span>{displayGroupName}</span>
                        </h3>
                        <div className="broadcast-modal-status-row">
                            <span className={`broadcast-pill ${isActive ? 'broadcast-pill-active' : 'broadcast-pill-paused'}`}>
                                <span className="broadcast-pill-dot" aria-hidden="true" />
                                {isActive ? 'Активна' : 'На паузі'}
                            </span>
                            {details?.scheduled_target_at && (
                                <span className="broadcast-pill broadcast-pill-telegram">
                                    <CheckIcon />
                                    <span>У відкладених Telegram</span>
                                </span>
                            )}
                            <button
                                type="button"
                                className="broadcast-schedule-link"
                                onClick={openInSchedule}
                                disabled={!!busyAction}
                            >
                                <span>У розкладі</span>
                                <ExternalLinkIcon />
                            </button>
                        </div>
                    </div>

                    <button
                        type="button"
                        className="broadcast-modal-close"
                        onClick={() => !busyAction && onClose?.()}
                        disabled={!!busyAction}
                        aria-label="Закрити вікно"
                        title="Закрити (Esc)"
                    >
                        <CloseIcon />
                    </button>
                </div>

                {/* Режим редагування або компактний перегляд */}
                {isEditing ? (
                    <div className="broadcast-modal-edit-form" onKeyDown={handleEditKeyDown}>
                        {draftRestored && (
                            <div className="draft-inline-notice">
                                <span>Відновлено незбережену чернетку редагування</span>
                                <button
                                    type="button"
                                    className="draft-clear-link"
                                    onClick={() => {
                                        if (item?.id) clearDraft(broadcastDraftKey(item.id))
                                        setDraftRestored(false)
                                        setDraft({
                                            message: details?.message ?? item.message ?? '',
                                            send_day: normalizeDayValue(details?.send_day),
                                            send_time: details?.send_time || '18:00',
                                            repeat_count: details?.repeat_count ?? 1,
                                        })
                                    }}
                                >
                                    Скинути
                                </button>
                            </div>
                        )}
                        <div className="broadcast-modal-edit-grid">
                            <label className="form-group" style={{ marginBottom: 0 }}>
                                <span className="form-label">День відправки</span>
                                <AppSelect
                                    value={draft.send_day}
                                    options={DAY_OPTIONS}
                                    onChange={(value) => setDraft((prev) => ({ ...prev, send_day: value }))}
                                    disabled={!!busyAction}
                                    ariaLabel="День відправки"
                                />
                            </label>
                            <label className="form-group" style={{ marginBottom: 0 }}>
                                <span className="form-label">Час</span>
                                <TimePicker
                                    value={draft.send_time}
                                    onChange={(value) => setDraft((prev) => ({ ...prev, send_time: value }))}
                                    disabled={!!busyAction}
                                    ariaLabel="Час відправки"
                                />
                            </label>
                            <label className="form-group" style={{ marginBottom: 0 }}>
                                <span className="form-label">Повторів (0 = безліміт)</span>
                                <NumberStepper
                                    value={draft.repeat_count}
                                    min={0}
                                    max={1000}
                                    onChange={(value) => setDraft((prev) => ({ ...prev, repeat_count: value }))}
                                    disabled={!!busyAction}
                                    ariaLabel="Кількість повторів"
                                />
                            </label>
                        </div>

                        <MessageComposer
                            value={draft.message}
                            setValue={(nextValue) => setDraft((prev) => ({ ...prev, message: nextValue }))}
                            context="auto_message"
                            onAlert={showToast}
                            disabled={!!busyAction}
                            label="Текст повідомлення та файли"
                            placeholder="Введіть текст розсилки або перетягніть файли сюди..."
                            rows={6}
                            editorRef={editTextareaRef}
                            fileInputRef={editFileInputRef}
                            onFileSelect={handleEditFileSelect}
                            pasteFromClipboard={pasteFromClipboard}
                            onPaste={handleEditPaste}
                            dropZoneRef={editDropZoneRef}
                            dragHandlers={dragHandlers}
                            isDragging={isDragging}
                            dropLabel="Відпустіть файли тут"
                            existingFiles={editExistingFiles}
                            files={editNewFiles}
                            selectedStickers={editStickers}
                            onAddSticker={addEditSticker}
                            onRemoveSticker={removeEditSticker}
                            onRemoveExistingFile={(file) => setEditExistingFiles((prev) => prev.filter((f) => f.id !== file.id))}
                            onRemoveFile={(_, idx) => setEditNewFiles((prev) => prev.filter((_, i) => i !== idx))}
                            defaultFileStorage="import"
                            existingFileStorage="auto"
                            onOpenFileError={(text) => showToast({ type: 'warning', text })}
                            allowFiles={true}
                            allowStickers={true}
                            allowFormatting={true}
                            allowMagic={true}
                            allowEmoji={true}
                        />
                    </div>
                ) : (
                    <div className="broadcast-modal-body">
                        {/* Єдина компактна інфо-панель із ключовими параметрами розсилки */}
                        <div className="broadcast-info-strip">
                            <div className="broadcast-info-cell">
                                <span className="broadcast-info-label">Наступна відправка</span>
                                <span className="broadcast-info-value">{formatShortDateTime(item.target_datetime)}</span>
                                {item.time_left && (
                                    <span className="broadcast-info-sub">{item.time_left}</span>
                                )}
                            </div>
                            <div className="broadcast-info-cell">
                                <span className="broadcast-info-label">Графік</span>
                                <span className="broadcast-info-value">
                                    {details ? `${getDayLabel(details.send_day)}, ${details.send_time}` : (loadingDetails ? '…' : '—')}
                                </span>
                                <span className="broadcast-info-sub">автоматично</span>
                            </div>
                            <div className="broadcast-info-cell">
                                <span className="broadcast-info-label">Повтори</span>
                                <span className="broadcast-info-value">{loadingDetails ? '…' : repeatSummary}</span>
                                <span className="broadcast-info-sub">відправлено</span>
                            </div>
                        </div>

                        {/* Картка повідомлення: подвійний клік відкриває швидке редагування */}
                        <div className="broadcast-modal-message-box">
                            <div className="broadcast-modal-message-head">
                                <span>Текст повідомлення</span>
                                <div className="broadcast-modal-message-tools">
                                    {!loadingDetails && (
                                        <span className="broadcast-dblclick-hint">Подвійний клік — редагувати</span>
                                    )}
                                    {displayMessage.trim() && (
                                        <button
                                            type="button"
                                            className={`broadcast-copy-btn ${copied ? 'copied' : ''}`}
                                            onClick={copyText}
                                        >
                                            {copied ? <CheckIcon /> : <CopyIcon />}
                                            <span>{copied ? 'Скопійовано' : 'Копіювати'}</span>
                                        </button>
                                    )}
                                </div>
                            </div>
                            <div
                                className="broadcast-modal-message-text"
                                onDoubleClick={startEditing}
                                title="Подвійний клік для швидкого редагування"
                            >
                                {plainDisplayMessage.trim()
                                    ? plainDisplayMessage
                                    : <span className="broadcast-empty-text">Без тексту (лише вкладення)</span>}
                            </div>

                            {files.length > 0 && (
                                <div className="broadcast-attachments-block">
                                    <div className="broadcast-attachments-label">Прикріплені файли ({files.length})</div>
                                    <div className="file-preview-list" style={{ marginTop: 0 }}>
                                        {files.map((file) => (
                                            <FilePreviewChip
                                                key={file.id || file.stored_filename}
                                                file={file}
                                                defaultStorage="auto"
                                                onOpenError={(text) => showToast({ type: 'warning', text })}
                                            />
                                        ))}
                                    </div>
                                </div>
                            )}

                            {stickers.length > 0 && (
                                <div className="broadcast-attachments-block">
                                    <div className="broadcast-attachments-label">Наліпки ({stickers.length})</div>
                                    <div className="selected-sticker-list" style={{ marginTop: 0 }}>
                                        {stickers.map((sticker, index) => (
                                            <span key={`broadcast-sticker-${index}`} className="history-sticker-chip">
                                                <StickerPreview sticker={sticker} />
                                            </span>
                                        ))}
                                    </div>
                                </div>
                            )}
                        </div>
                    </div>
                )}

                {/* Нижня панель дій або плавне вбудоване підтвердження */}
                <div className="broadcast-modal-footer">
                    {isEditing ? (
                        <>
                            <span className="broadcast-shortcut-hint">Ctrl + Enter — зберегти</span>
                            <div className="broadcast-modal-actions-right">
                                <button
                                    type="button"
                                    className="btn btn-secondary"
                                    onClick={cancelEditing}
                                    disabled={!!busyAction}
                                >
                                    Скасувати
                                </button>
                                <button
                                    type="button"
                                    className="btn btn-primary"
                                    onClick={handleSave}
                                    disabled={!!busyAction}
                                >
                                    {busyAction === 'save' ? 'Зберігаю…' : 'Зберегти зміни'}
                                </button>
                            </div>
                        </>
                    ) : confirmAction === 'send-now' ? (
                        <div className="broadcast-confirm-bar">
                            <span className="broadcast-confirm-text">
                                Надіслати це повідомлення у групу прямо зараз?
                            </span>
                            <div className="broadcast-modal-actions-right">
                                <button
                                    type="button"
                                    className="btn btn-secondary"
                                    onClick={() => setConfirmAction('')}
                                    disabled={!!busyAction}
                                >
                                    Скасувати
                                </button>
                                <button
                                    type="button"
                                    className="btn btn-primary"
                                    onClick={handleSendNow}
                                    disabled={!!busyAction}
                                >
                                    <SendIcon />
                                    <span>{busyAction === 'send-now' ? 'Відправка…' : 'Так, надіслати'}</span>
                                </button>
                            </div>
                        </div>
                    ) : confirmAction === 'delete' ? (
                        <div className="broadcast-confirm-bar broadcast-confirm-danger">
                            <span className="broadcast-confirm-text">
                                Видалити цю розсилку з розкладу?
                            </span>
                            <div className="broadcast-modal-actions-right">
                                <button
                                    type="button"
                                    className="btn btn-secondary"
                                    onClick={() => setConfirmAction('')}
                                    disabled={!!busyAction}
                                >
                                    Скасувати
                                </button>
                                <button
                                    type="button"
                                    className="btn broadcast-btn-danger-solid"
                                    onClick={handleDelete}
                                    disabled={!!busyAction}
                                >
                                    <TrashIcon />
                                    <span>{busyAction === 'delete' ? 'Видаляю…' : 'Так, видалити'}</span>
                                </button>
                            </div>
                        </div>
                    ) : (
                        <>
                            <div className="broadcast-modal-actions-left">
                                <button
                                    type="button"
                                    className="btn broadcast-btn-ghost"
                                    onClick={handleToggleActive}
                                    disabled={!!busyAction || loadingDetails}
                                >
                                    {isActive ? <PauseIcon /> : <PlayIcon />}
                                    <span>{busyAction === 'toggle' ? '…' : isActive ? 'Пауза' : 'Увімкнути'}</span>
                                </button>
                                <button
                                    type="button"
                                    className="btn broadcast-btn-ghost broadcast-btn-danger-ghost"
                                    onClick={() => setConfirmAction('delete')}
                                    disabled={!!busyAction}
                                >
                                    <TrashIcon />
                                    <span>Видалити</span>
                                </button>
                            </div>
                            <div className="broadcast-modal-actions-right">
                                <button
                                    type="button"
                                    className="btn btn-secondary"
                                    onClick={() => setConfirmAction('send-now')}
                                    disabled={!!busyAction || loadingDetails}
                                    title="Надіслати це повідомлення в групу прямо зараз"
                                >
                                    <SendIcon />
                                    <span>Надіслати зараз</span>
                                </button>
                                <button
                                    type="button"
                                    className="btn btn-primary"
                                    onClick={startEditing}
                                    disabled={!!busyAction || loadingDetails}
                                >
                                    <EditIcon />
                                    <span>Редагувати</span>
                                </button>
                            </div>
                        </>
                    )}
                </div>
            </div>
        </div>
    )
}
