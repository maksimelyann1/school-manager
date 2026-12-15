import { useState, useEffect, useRef } from 'react'
import { useLocation } from 'react-router-dom'
import { useNotificationFocus } from '../components/NotificationNavigation'
import FilePreviewChip from '../components/FilePreviewChip'
import FloatingPanel from '../components/FloatingPanel'
import GroupAvatar from '../components/GroupAvatar'
import MessageComposer from '../components/MessageComposer'
import StickerPreview from '../components/StickerPreview'
import { useToast } from '../components/ToastProvider'
import { AppSelect, NumberStepper, TimePicker } from '../components/FormControls'
import { useApi } from '../hooks/useApi'
import { useClipboardFiles } from '../hooks/useClipboardFiles'
import { useDragDropFiles } from '../hooks/useDragDropFiles'
import { getSearchVariations } from '../utils/search'
import { clearDraft, readDraft, writeDraft } from '../utils/draftStorage'
import { getFileName, getFileType, isServerFile, stickerKey, toServerFile } from '../utils/fileInputs'

const AUTO_CREATE_DRAFT_KEY = 'auto_message_create'
const autoEditDraftKey = (id) => `auto_message_edit_${id}`
const followupDraftKey = (key) => `auto_message_followup_${key}`

const DAYS = [
    { value: 'daily', label: 'щоденно' },
    { value: 'mon', label: 'понеділок' },
    { value: 'tue', label: 'вівторок' },
    { value: 'wed', label: 'середа' },
    { value: 'thu', label: 'четвер' },
    { value: 'fri', label: "п'ятниця" },
    { value: 'sat', label: 'субота' },
    { value: 'sun', label: 'неділя' }
]

const DEFAULT_ABSENT_FOLLOWUP_TEMPLATE = `Вітаю, шановні батьки!😊

👋Чекаємо на урок наших розумників у {next_lesson_day} о {next_lesson_time_dot} ⏰ за графіком !!

❗️На відпрацювання об {makeup_time}🔔 {absents}!

✅Прошу поставте ➕ або лайк 👍, що ознайомились та будете на уроці👩‍💻

✅ Прохання попереджати, якщо когось з дітей не буде😊

Всім гарних вихідних 🍰☕️`

const DEFAULT_NO_ABSENTS_FOLLOWUP_TEMPLATE = `Вітаю, шановні батьки!😊

👋Чекаємо на урок наших розумників завтра у {next_lesson_day} о {next_lesson_time_dot} ⏰ за графіком !!

🇺🇦 Одягайте вишиванку або білу футболку - буде тематичний урок.

✅Прошу поставте ➕ або лайк 👍, що ознайомились та будете  на  уроці👩‍💻

✅ Прохання попереджати, якщо когось з дітей не буде😊

Всім гарних вихідних  🦋`

const FOLLOWUP_PLACEHOLDERS = [
    { token: '{absents}', label: 'Відсутні' },
    { token: '{makeup_time}', label: 'Час відпрацювання' },
    { token: '{next_lesson_day}', label: 'День наступного уроку' },
    { token: '{next_lesson_time_dot}', label: 'Час наступного уроку' },
    { token: '{group}', label: 'Група' },
    { token: '{course}', label: 'Курс' },
    { token: '{lesson_code}', label: 'Урок' }
]

const FOLLOWUP_TEMPLATE_CARDS = [
    {
        key: 'absent_followup_template',
        title: 'Якщо є відсутні',
        description: 'Повідомлення з часом відпрацювання та іменами відсутніх.',
        defaultTemplate: DEFAULT_ABSENT_FOLLOWUP_TEMPLATE
    },
    {
        key: 'no_absents_followup_template',
        title: 'Якщо відсутніх немає',
        description: 'Звичайне нагадування батькам про наступний урок.',
        defaultTemplate: DEFAULT_NO_ABSENTS_FOLLOWUP_TEMPLATE
    }
]

const followupPreview = (value) => {
    const firstLine = String(value || '').split(/\r?\n/).map(line => line.trim()).find(Boolean)
    return firstLine || 'Шаблон порожній'
}

function TrashIcon() {
    return (
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" aria-hidden="true">
            <path d="M3 6h18" />
            <path d="M8 6V4h8v2" />
            <path d="M19 6l-1 14H6L5 6" />
            <path d="M10 11v5" />
            <path d="M14 11v5" />
        </svg>
    )
}

function AutoMessages() {
    const location = useLocation()
    const focusedMessage = new URLSearchParams(location.search).get('message_id')
    const [autoMessages, setAutoMessages] = useState([])
    const [groups, setGroups] = useState([])
    const [loading, setLoading] = useState(false)
    const [showForm, setShowForm] = useState(false)
    const { showToast } = useToast()
    const setAlert = showToast
    const apiClient = useApi()
    const [templates, setTemplates] = useState([])
    const [formFiles, setFormFiles] = useState([])
    const [selectedStickers, setSelectedStickers] = useState([])
    const [isSaving, setIsSaving] = useState(false)
    const [followupSettings, setFollowupSettings] = useState(null)
    const [isSavingFollowupSettings, setIsSavingFollowupSettings] = useState(false)
    const [activeFollowupTemplate, setActiveFollowupTemplate] = useState(null)
    const [editingId, setEditingId] = useState(null)
    const [editDraft, setEditDraft] = useState(null)
    const textareaRef = useRef(null)
    const followupEditorRefs = useRef({})
    const fileInputRef = useRef(null)
    const dropZoneRef = useRef(null)
    const groupPickerRef = useRef(null)
    const groupPickerControlRef = useRef(null)
    const groupPickerDropdownRef = useRef(null)
    const savingRef = useRef(false)
    const [groupSearchQuery, setGroupSearchQuery] = useState('')
    const [isGroupPickerOpen, setIsGroupPickerOpen] = useState(false)
    // Фільтри для списку автоповідомлень
    const [listSearchQuery, setListSearchQuery] = useState('')
    const [listDayFilter, setListDayFilter] = useState('all')
    const [listStatusFilter, setListStatusFilter] = useState('all')
    // Індикатор відновленої чернетки створення
    const [hasCreateDraft, setHasCreateDraft] = useState(() => Boolean(readDraft(AUTO_CREATE_DRAFT_KEY)))
    const [createDraftRestored, setCreateDraftRestored] = useState(false)

    const [formData, setFormData] = useState({
        group_ids: [],
        message: '',
        send_time: '18:00',
        send_day: 'mon',
        repeat_count: 1
    })

    useEffect(() => {
        fetchData()
        fetchTemplates()
        fetchFollowupSettings()
    }, [location.key])
    useNotificationFocus(focusedMessage ? `auto-message-${focusedMessage}` : null,
        !loading && autoMessages.some(msg => String(msg.id) === focusedMessage), location.key)

    useEffect(() => {
        const handlePointerDown = (event) => {
            const insidePicker = groupPickerRef.current && groupPickerRef.current.contains(event.target)
            const insideDropdown = groupPickerDropdownRef.current && groupPickerDropdownRef.current.contains(event.target)
            if (!insidePicker && !insideDropdown) {
                setIsGroupPickerOpen(false)
            }
        }

        document.addEventListener('mousedown', handlePointerDown)
        return () => document.removeEventListener('mousedown', handlePointerDown)
    }, [])

    const fetchData = async () => {
        setLoading(true)
        try {
            const [autoMessagesData, groupsData] = await Promise.all([
                apiClient.get('/auto-messages/', { toast: false }),
                apiClient.get('/groups/', { toast: false })
            ])
            setAutoMessages(autoMessagesData)
            setGroups(groupsData)
        } catch (error) {
            setAlert({ type: 'error', text: '\u041f\u043e\u043c\u0438\u043b\u043a\u0430 \u0437\u0430\u0432\u0430\u043d\u0442\u0430\u0436\u0435\u043d\u043d\u044f \u0430\u0432\u0442\u043e\u043f\u043e\u0432\u0456\u0434\u043e\u043c\u043b\u0435\u043d\u044c' })
        }
        setLoading(false)
    }

    const fetchTemplates = async () => {
        try {
            const data = await apiClient.get('/templates/', { toast: false })
            setTemplates(data)
        } catch (error) {
            console.error('Templates loading error:', error)
        }
    }

    const fetchFollowupSettings = async () => {
        try {
            const data = await apiClient.get('/parents-report/settings', { toast: false })
            // Відновлюємо незбережені чернетки шаблонів після звіту, якщо вони є
            const restored = { ...data }
            for (const card of FOLLOWUP_TEMPLATE_CARDS) {
                const saved = readDraft(followupDraftKey(card.key))
                if (typeof saved === 'string' && saved.trim() && saved !== (data[card.key] || '')) {
                    restored[card.key] = saved
                }
            }
            setFollowupSettings(restored)
        } catch (error) {
            console.error('Follow-up settings loading error:', error)
        }
    }

    const resetForm = (discardDraft = true) => {
        setFormData({
            group_ids: [],
            message: '',
            send_time: '18:00',
            send_day: 'mon',
            repeat_count: 1
        })
        setFormFiles([])
        setSelectedStickers([])
        setIsDragging(false)
        setGroupSearchQuery('')
        setIsGroupPickerOpen(false)
        setCreateDraftRestored(false)
        if (discardDraft) {
            clearDraft(AUTO_CREATE_DRAFT_KEY)
            setHasCreateDraft(false)
        }
        if (fileInputRef.current) {
            fileInputRef.current.value = ''
        }
    }

    // Автозбереження чернетки форми нового автоповідомлення
    useEffect(() => {
        if (!showForm) return undefined
        const timer = setTimeout(() => {
            if (formData.message.trim() || (formData.group_ids && formData.group_ids.length > 0)) {
                writeDraft(AUTO_CREATE_DRAFT_KEY, {
                    group_ids: formData.group_ids || [],
                    message: formData.message,
                    send_time: formData.send_time,
                    send_day: formData.send_day,
                    repeat_count: formData.repeat_count,
                })
                setHasCreateDraft(true)
            } else {
                clearDraft(AUTO_CREATE_DRAFT_KEY)
                setHasCreateDraft(false)
            }
        }, 300)
        return () => clearTimeout(timer)
    }, [showForm, formData])

    // Автозбереження інлайн-редагування автоповідомлення
    useEffect(() => {
        if (!editingId || !editDraft) return undefined
        const timer = setTimeout(() => {
            writeDraft(autoEditDraftKey(editingId), editDraft)
        }, 300)
        return () => clearTimeout(timer)
    }, [editingId, editDraft])

    const updateFollowupSetting = (key, value) => {
        setFollowupSettings(prev => ({ ...(prev || {}), [key]: value }))
        if (FOLLOWUP_TEMPLATE_CARDS.some(card => card.key === key)) {
            if (String(value || '').trim()) {
                writeDraft(followupDraftKey(key), String(value))
            } else {
                clearDraft(followupDraftKey(key))
            }
        }
    }

    const saveFollowupSettings = async () => {
        if (!followupSettings) return
        setIsSavingFollowupSettings(true)
        try {
            const payload = {
                absent_followup_enabled: !!followupSettings.absent_followup_enabled,
                absent_followup_schedule_mode: followupSettings.absent_followup_schedule_mode || 'after_report',
                absent_followup_delay_minutes: Number(followupSettings.absent_followup_delay_minutes ?? 5),
                absent_followup_before_lesson_time: followupSettings.absent_followup_before_lesson_time || '20:00',
                absent_followup_template: followupSettings.absent_followup_template || '',
                no_absents_followup_template: followupSettings.no_absents_followup_template || ''
            }
            const data = await apiClient.put('/parents-report/settings', payload, { toast: false })
            setFollowupSettings(data)
            FOLLOWUP_TEMPLATE_CARDS.forEach(card => clearDraft(followupDraftKey(card.key)))
            setAlert({ type: 'success', text: 'Налаштування відпрацювання збережено' })
        } catch (error) {
            setAlert({ type: 'error', text: error.message || 'Помилка збереження налаштувань' })
        } finally {
            setIsSavingFollowupSettings(false)
        }
    }

    const resetFollowupTemplate = (key) => {
        const template = FOLLOWUP_TEMPLATE_CARDS.find(card => card.key === key)?.defaultTemplate || DEFAULT_ABSENT_FOLLOWUP_TEMPLATE
        setFollowupSettings(prev => ({
            ...(prev || {}),
            [key]: template
        }))
    }

    const toggleFollowupTemplate = (key) => {
        const nextKey = activeFollowupTemplate === key ? null : key
        setActiveFollowupTemplate(nextKey)
        if (nextKey) {
            setTimeout(() => followupEditorRefs.current[nextKey]?.focus?.(), 0)
        }
    }

    const insertFollowupText = (text, templateKey = activeFollowupTemplate) => {
        if (!templateKey) return

        const editor = followupEditorRefs.current[templateKey]
        if (editor?.insertText) {
            editor.insertText(text)
            return
        }

        setFollowupSettings(prev => ({
            ...(prev || {}),
            [templateKey]: `${prev?.[templateKey] || ''}${text}`
        }))
    }

    const insertFollowupPlaceholder = (token) => {
        insertFollowupText(token)
    }

    const toggleForm = () => {
        if (savingRef.current) return
        const next = !showForm
        if (next) {
            const saved = readDraft(AUTO_CREATE_DRAFT_KEY)
            if (saved && (saved.message?.trim() || (saved.group_ids && saved.group_ids.length > 0))) {
                setFormData({
                    group_ids: Array.isArray(saved.group_ids) ? saved.group_ids.map(String) : [],
                    message: saved.message || '',
                    send_time: saved.send_time || '18:00',
                    send_day: saved.send_day || 'mon',
                    repeat_count: saved.repeat_count ?? 1,
                })
                setCreateDraftRestored(true)
            } else {
                setCreateDraftRestored(false)
            }
            setShowForm(true)
        } else {
            // При згортанні зберігаємо чернетку, щоб не втратити текст випадково
            setShowForm(false)
        }
    }

    // Дублювання існуючої розсилки у форму створення (користувач лише обирає потрібну групу/групи)
    const duplicateAutoMessage = (msg) => {
        const existingFiles = (msg.files || [])
            .filter(file => file.exists !== false)
            .map(file => toServerFile(file, 'auto'))
        setFormData({
            group_ids: [],
            message: msg.message || '',
            send_time: msg.send_time || '18:00',
            send_day: msg.send_day || 'mon',
            repeat_count: msg.repeat_count ?? 1,
        })
        setFormFiles(existingFiles)
        setSelectedStickers(Array.isArray(msg.stickers) ? msg.stickers : [])
        setCreateDraftRestored(false)
        setShowForm(true)
        setIsGroupPickerOpen(true)
        window.scrollTo({ top: 0, behavior: 'smooth' })
        setAlert({ type: 'info', text: 'Розсилку скопійовано у форму — виберіть групу або кілька груп і натисніть «Зберегти»' })
    }

    const appendFormFiles = (filesToAdd) => {
        const usableFiles = Array.from(filesToAdd || []).filter(Boolean)
        if (usableFiles.length > 0) {
            setFormFiles(prev => [...prev, ...usableFiles])
        }
    }

    const appendStickers = (stickersToAdd) => {
        const usableStickers = Array.from(stickersToAdd || []).filter(stickerKey)
        if (usableStickers.length === 0) return

        setSelectedStickers(prev => {
            const known = new Set(prev.map(stickerKey))
            const next = [...prev]
            for (const sticker of usableStickers) {
                const key = stickerKey(sticker)
                if (known.has(key)) continue
                if (next.length >= 12) {
                    setAlert({ type: 'warning', text: 'Можна додати до 12 наліпок в одне автоповідомлення.' })
                    break
                }
                known.add(key)
                next.push(sticker)
            }
            return next
        })
    }

    const importRemoteFile = async (url, filename = '') => {
        const data = await apiClient.post('/messages/import-url', { url, filename }, { toast: false })
        appendFormFiles([toServerFile(data, 'import')])
        setAlert({ type: 'success', text: `Файл додано: ${data.filename}` })
    }

    const { addFilesFromClipboardData, pasteFromClipboard } = useClipboardFiles({
        appendFiles: appendFormFiles,
        importRemoteFile,
        showToast: setAlert,
        hintText: '\u041d\u0430\u0442\u0438\u0441\u043d\u0456\u0442\u044c Ctrl+V \u0443 \u043f\u043e\u043b\u0456 \u0442\u0435\u043a\u0441\u0442\u0443 \u0430\u0432\u0442\u043e\u043f\u043e\u0432\u0456\u0434\u043e\u043c\u043b\u0435\u043d\u043d\u044f, \u0449\u043e\u0431 \u0432\u0441\u0442\u0430\u0432\u0438\u0442\u0438 \u0444\u0430\u0439\u043b \u0437 \u0431\u0443\u0444\u0435\u0440\u0430.',
        blockedText: '\u0414\u043e\u0441\u0442\u0443\u043f \u0434\u043e \u0431\u0443\u0444\u0435\u0440\u0430 \u0437\u0430\u0431\u043b\u043e\u043a\u043e\u0432\u0430\u043d\u043e. \u0421\u043f\u0440\u043e\u0431\u0443\u0439\u0442\u0435 Ctrl+V \u0443 \u043f\u043e\u043b\u0456 \u0442\u0435\u043a\u0441\u0442\u0443 \u0430\u0432\u0442\u043e\u043f\u043e\u0432\u0456\u0434\u043e\u043c\u043b\u0435\u043d\u043d\u044f.'
    })

    const { isDragging, setIsDragging, dragHandlers } = useDragDropFiles({
        dropZoneRef,
        appendFiles: appendFormFiles,
        importRemoteFile,
        showToast: setAlert,
        errorText: '\u041d\u0435 \u0432\u0434\u0430\u043b\u043e\u0441\u044f \u0434\u043e\u0434\u0430\u0442\u0438 \u0444\u0430\u0439\u043b \u0437 \u0431\u0440\u0430\u0443\u0437\u0435\u0440\u0430'
    })

    const insertTemplate = (selectedValue) => {
        const rawValue = selectedValue?.target ? selectedValue.target.value : selectedValue
        const id = parseInt(rawValue)
        if (!id) return
        const tmpl = templates.find(t => t.id === id)
        if (tmpl) {
            if (tmpl.text) {
                setFormData(prev => ({
                    ...prev,
                    message: prev.message ? `${prev.message}\n\n${tmpl.text}` : tmpl.text
                }))
            }
            const templateFiles = tmpl.files || []
            const existingFiles = templateFiles.filter(file => file.exists !== false)
            const missingFiles = templateFiles.filter(file => file.exists === false)
            appendFormFiles(existingFiles.map(file => toServerFile(file, 'template')))
            appendStickers(tmpl.stickers || [])
            if (missingFiles.length > 0) {
                setAlert({
                    type: 'warning',
                    text: `Текст шаблону додано, але файли не знайдено: ${missingFiles.map(getFileName).join(', ')}`
                })
            }
        }
    }

    const handleFileSelect = (e) => {
        appendFormFiles(e.target.files)
        e.target.value = ''
    }

    const handlePaste = async (e) => {
        try {
            const handled = await addFilesFromClipboardData(e.clipboardData, () => e.preventDefault())
            if (handled) return
        } catch (error) {
            e.preventDefault()
            setAlert({ type: 'error', text: error.message || 'Не вдалося вставити файл з буфера' })
        }
    }

    const removeFile = (index) => {
        setFormFiles(prev => prev.filter((_, i) => i !== index))
    }

    const addSticker = (sticker) => {
        const stickerKey = sticker?.file_id || `${sticker?.pack_short_name || ''}:${sticker?.document_id || sticker?.id || ''}`
        if (!stickerKey) return
        setSelectedStickers(prev => {
            if (prev.some(item => (item.file_id || `${item.pack_short_name || ''}:${item.document_id || item.id || ''}`) === stickerKey)) {
                return prev
            }
            if (prev.length >= 12) {
                setAlert({ type: 'warning', text: 'Можна додати до 12 наліпок в одне автоповідомлення.' })
                return prev
            }
            return [...prev, sticker]
        })
    }

    const removeSticker = (sticker) => {
        const stickerKey = sticker?.file_id || `${sticker?.pack_short_name || ''}:${sticker?.document_id || sticker?.id || ''}`
        setSelectedStickers(prev => prev.filter(item => {
            const itemKey = item.file_id || `${item.pack_short_name || ''}:${item.document_id || item.id || ''}`
            return itemKey !== stickerKey
        }))
    }

    const createAutoMessage = async () => {
        if (savingRef.current) return
        const targetGroupIds = (formData.group_ids || []).map(id => parseInt(id, 10)).filter(id => id > 0)
        if (targetGroupIds.length === 0) {
            setAlert({ type: 'error', text: 'Виберіть хоча б одну групу!' })
            return
        }
        if (!formData.message.trim() && formFiles.length === 0 && selectedStickers.length === 0) {
            setAlert({ type: 'error', text: 'Додайте текст, файл або наліпку!' })
            return
        }

        savingRef.current = true
        setIsSaving(true)

        try {
            const payload = new FormData()
            const localFiles = formFiles.filter(file => !isServerFile(file))
            const storedFiles = formFiles
                .filter(isServerFile)
                .map(file => ({
                    storage: file.storage,
                    stored_filename: file.stored_filename,
                    filename: getFileName(file),
                    type: getFileType(file),
                    size: file.size || 0
                }))

            payload.append('message', formData.message.trim())
            payload.append('send_time', formData.send_time)
            payload.append('send_day', formData.send_day)
            payload.append('repeat_count', String(formData.repeat_count))
            payload.append('stored_files', JSON.stringify(storedFiles))
            payload.append('stickers', JSON.stringify(selectedStickers.map(sticker => ({
                file_id: sticker.file_id,
                document_id: sticker.document_id || sticker.id,
                emoji: sticker.emoji,
                mime_type: sticker.mime_type,
                pack_short_name: sticker.pack_short_name,
                thumb_url: sticker.thumb_url,
                animation_url: sticker.animation_url,
                preview_url: sticker.preview_url,
                is_animated: sticker.is_animated,
                is_video: sticker.is_video,
                file_name: sticker.file_name
            }))))
            localFiles.forEach(file => payload.append('files', file))

            if (targetGroupIds.length === 1) {
                payload.append('group_id', String(targetGroupIds[0]))
                await apiClient.form('/auto-messages/', payload, 'POST', { toast: false })
                setAlert({ type: 'success', text: 'Автоповідомлення створено!' })
            } else {
                payload.append('group_ids', JSON.stringify(targetGroupIds))
                const res = await apiClient.form('/auto-messages/bulk', payload, 'POST', { toast: false })
                setAlert({ type: 'success', text: res.message || `Створено автоповідомлень: ${targetGroupIds.length}` })
            }
            setShowForm(false)
            resetForm(true)
            fetchData()
        } catch (error) {
            setAlert({ type: 'error', text: error.message || 'Помилка підключення' })
        } finally {
            savingRef.current = false
            setIsSaving(false)
        }
    }

    const deleteAutoMessage = async (id) => {
        if (!confirm('Видалити це автоповідомлення?')) return

        try {
            await apiClient.delete(`/auto-messages/${id}`, { toast: false })
            fetchData()
            setAlert({ type: 'success', text: 'Автоповідомлення видалено' })
        } catch (error) {
            setAlert({ type: 'error', text: error.message || 'Помилка видалення' })
        }
    }

    const toggleAutoMessage = async (id) => {
        try {
            await apiClient.request('PUT', `/auto-messages/${id}/toggle`, undefined, { toast: false })
            fetchData()
            setAlert({ type: 'success', text: 'Статус автоповідомлення змінено' })
        } catch (error) {
            setAlert({ type: 'error', text: error.message || 'Помилка' })
        }
    }

    const startEditAutoMessage = (msg) => {
        const savedDraft = readDraft(autoEditDraftKey(msg.id))
        setEditingId(msg.id)
        if (savedDraft && typeof savedDraft.message === 'string') {
            setEditDraft({
                message: savedDraft.message,
                send_day: savedDraft.send_day || msg.send_day || 'mon',
                send_time: savedDraft.send_time || msg.send_time || '18:00',
                repeat_count: savedDraft.repeat_count ?? msg.repeat_count ?? 1,
            })
        } else {
            setEditDraft({
                message: msg.message || '',
                send_day: msg.send_day || 'mon',
                send_time: msg.send_time || '18:00',
                repeat_count: msg.repeat_count ?? 1
            })
        }
    }

    const cancelEditAutoMessage = () => {
        if (editingId) clearDraft(autoEditDraftKey(editingId))
        setEditingId(null)
        setEditDraft(null)
    }

    const saveAutoMessageEdit = async (id) => {
        if (!editDraft) return
        try {
            await apiClient.put(`/auto-messages/${id}`, {
                message: editDraft.message,
                send_day: editDraft.send_day,
                send_time: editDraft.send_time,
                repeat_count: Number(editDraft.repeat_count ?? 1)
            }, { toast: false })
            clearDraft(autoEditDraftKey(id))
            setEditingId(null)
            setEditDraft(null)
            await fetchData()
            setAlert({ type: 'success', text: 'Автоповідомлення оновлено' })
        } catch (error) {
            setAlert({ type: 'error', text: error.message || 'Помилка оновлення' })
        }
    }

    const getGroupName = (groupId) => {
        const group = groups.find(g => g.id === groupId)
        return group ? group.name : 'Невідома група'
    }

    const getDayLabel = (value) => {
        return DAYS.find(day => day.value === value || day.label === value)?.label || value
    }

    const selectedGroupIdSet = new Set((formData.group_ids || []).map(String))
    const selectedGroupsList = groups.filter(group => selectedGroupIdSet.has(String(group.id)))
    const groupSearchTerms = getSearchVariations(groupSearchQuery)
    const filteredPickerGroups = groups.filter(group => {
        const query = groupSearchQuery.trim()
        if (!query) return true

        const searchable = [
            group.name,
            group.category_name,
            group.telegram_id,
            group.lesson_day,
            group.lesson_time
        ].filter(Boolean).join(' ').toLowerCase()

        return groupSearchTerms.some(term => searchable.includes(term))
    })
    const pickerCategories = [...new Set(
        filteredPickerGroups
            .map(group => group.category_name)
            .filter(Boolean)
    )]
    const pickerGroupsByCategory = [
        ...pickerCategories.map(categoryName => ({
            label: `📁 ${categoryName}`,
            groups: filteredPickerGroups.filter(group => group.category_name === categoryName)
        })),
        ...(filteredPickerGroups.some(group => !group.category_name)
            ? [{
                label: 'Без категорії',
                groups: filteredPickerGroups.filter(group => !group.category_name)
            }]
            : [])
    ]

    const togglePickerGroup = (group) => {
        const gid = String(group.id)
        setFormData(prev => {
            const current = (prev.group_ids || []).map(String)
            const exists = current.includes(gid)
            return {
                ...prev,
                group_ids: exists ? current.filter(id => id !== gid) : [...current, gid]
            }
        })
    }

    const selectCategoryPickerGroups = (sectionGroups) => {
        const sectionIds = sectionGroups.map(g => String(g.id))
        setFormData(prev => {
            const current = new Set((prev.group_ids || []).map(String))
            const allSelected = sectionIds.every(id => current.has(id))
            if (allSelected) {
                sectionIds.forEach(id => current.delete(id))
            } else {
                sectionIds.forEach(id => current.add(id))
            }
            return { ...prev, group_ids: Array.from(current) }
        })
    }

    const removeSelectedPickerGroup = (groupId) => {
        const gid = String(groupId)
        setFormData(prev => ({
            ...prev,
            group_ids: (prev.group_ids || []).filter(id => String(id) !== gid)
        }))
    }

    const clearAllPickerGroups = () => {
        setFormData(prev => ({ ...prev, group_ids: [] }))
        setGroupSearchQuery('')
    }

    // Фільтрований список автоповідомлень за пошуком, днем тижня і статусом
    const filteredAutoMessages = autoMessages.filter(msg => {
        if (listStatusFilter === 'active' && !msg.is_active) return false
        if (listStatusFilter === 'paused' && msg.is_active) return false
        if (listDayFilter !== 'all') {
            const normalizedDay = DAYS.find(d => d.value === msg.send_day || d.label === msg.send_day)?.value || msg.send_day
            if (normalizedDay !== listDayFilter) return false
        }
        const q = listSearchQuery.trim()
        if (!q) return true
        const vars = getSearchVariations(q)
        const haystack = `${getGroupName(msg.group_id)} ${msg.message || ''}`.toLowerCase()
        return vars.some(term => haystack.includes(term))
    })
    const hasActiveListFilters = Boolean(listSearchQuery.trim() || listDayFilter !== 'all' || listStatusFilter !== 'all')

    const renderFollowupSettingsCard = () => {
        if (!followupSettings) return null

        return (
            <div className="card absent-followup-card">
                <div className="absent-followup-header">
                    <div>
                        <h3 className="card-title">Повідомлення після звіту</h3>
                        <p>Програма автоматично підготує нагадування після успішного звіту і запланує його перед наступним уроком.</p>
                    </div>
                    <label className="parents-inline-toggle absent-followup-toggle">
                        <input
                            type="checkbox"
                            checked={!!followupSettings.absent_followup_enabled}
                            onChange={(event) => updateFollowupSetting('absent_followup_enabled', event.target.checked)}
                        />
                        <span className="parents-inline-toggle-track">
                            <span className="parents-inline-toggle-thumb" />
                        </span>
                        <span className="parents-inline-toggle-state">
                            {followupSettings.absent_followup_enabled ? 'Увімкнено' : 'Вимкнено'}
                        </span>
                    </label>
                </div>

                <div className="absent-followup-grid">
                    <label className="form-group">
                        <span className="form-label">Коли створювати</span>
                        <AppSelect
                            value={followupSettings.absent_followup_schedule_mode || 'after_report'}
                            options={[
                                { value: 'after_report', label: 'Після відправки звіту' },
                                { value: 'before_next_lesson', label: 'Перед наступним уроком' }
                            ]}
                            onChange={(value) => updateFollowupSetting('absent_followup_schedule_mode', value)}
                            ariaLabel="Коли створювати відкладене повідомлення"
                        />
                    </label>

                    {followupSettings.absent_followup_schedule_mode === 'before_next_lesson' ? (
                        <label className="form-group">
                            <span className="form-label">Час попереднього дня</span>
                            <TimePicker
                                value={followupSettings.absent_followup_before_lesson_time || '20:00'}
                                onChange={(value) => updateFollowupSetting('absent_followup_before_lesson_time', value)}
                                ariaLabel="Час відкладеного повідомлення перед наступним уроком"
                            />
                        </label>
                    ) : (
                        <label className="form-group">
                            <span className="form-label">Через скільки хв створити</span>
                            <NumberStepper
                                value={followupSettings.absent_followup_delay_minutes ?? 5}
                                min={0}
                                max={10080}
                                onChange={(value) => updateFollowupSetting('absent_followup_delay_minutes', value)}
                                ariaLabel="Затримка після звіту"
                            />
                        </label>
                    )}
                </div>

                <div className="followup-scenario-list">
                    {FOLLOWUP_TEMPLATE_CARDS.map(card => {
                        const isOpen = activeFollowupTemplate === card.key
                        const value = followupSettings[card.key] || ''
                        const followupEditorRef = {
                            get current() {
                                return followupEditorRefs.current[card.key] || null
                            },
                            set current(node) {
                                if (node) followupEditorRefs.current[card.key] = node
                                else delete followupEditorRefs.current[card.key]
                            }
                        }

                        return (
                            <section key={card.key} className={`followup-scenario-card ${isOpen ? 'open' : ''}`}>
                                <button
                                    type="button"
                                    className="followup-scenario-summary"
                                    onClick={() => toggleFollowupTemplate(card.key)}
                                    aria-expanded={isOpen}
                                >
                                    <span className="followup-scenario-icon">{card.key === 'absent_followup_template' ? '🔔' : '✅'}</span>
                                    <span className="followup-scenario-main">
                                        <strong>{card.title}</strong>
                                        <small>{card.description}</small>
                                        <span>{followupPreview(value)}</span>
                                    </span>
                                    <span className="followup-scenario-action">{isOpen ? 'Згорнути' : 'Редагувати'}</span>
                                </button>

                                {isOpen && (
                                    <div className="followup-scenario-editor">
                                        <MessageComposer
                                            value={value}
                                            setValue={(nextText) => updateFollowupSetting(card.key, nextText)}
                                            context="auto_message"
                                            onAlert={setAlert}
                                            disabled={isSavingFollowupSettings}
                                            rows={7}
                                            editorRef={followupEditorRef}
                                            allowFiles={false}
                                            allowStickers={false}
                                            editorClassName="form-textarea absent-followup-template"
                                            placeholder={'\u041d\u0430\u043f\u0438\u0448\u0456\u0442\u044c \u043f\u043e\u0432\u0456\u0434\u043e\u043c\u043b\u0435\u043d\u043d\u044f...'}
                                            placeholderTokens={FOLLOWUP_PLACEHOLDERS}
                                        />

                                        <div className="followup-placeholder-panel">
                                            <span>Вставити змінну</span>
                                            <div className="followup-placeholder-list">
                                                {FOLLOWUP_PLACEHOLDERS.map(item => (
                                                    <button
                                                        key={item.token}
                                                        type="button"
                                                        className="followup-placeholder-chip"
                                                        onClick={() => insertFollowupPlaceholder(item.token)}
                                                        title={item.token}
                                                    >
                                                        {item.label}
                                                    </button>
                                                ))}
                                            </div>
                                        </div>

                                        <div className="followup-editor-actions">
                                            <button
                                                type="button"
                                                className="btn btn-secondary btn-sm"
                                                onClick={() => resetFollowupTemplate(card.key)}
                                            >
                                                Повернути шаблон
                                            </button>
                                        </div>
                                    </div>
                                )}
                            </section>
                        )
                    })}
                </div>

                <div className="absent-followup-actions">
                    <button
                        type="button"
                        className="btn btn-primary btn-sm"
                        onClick={saveFollowupSettings}
                        disabled={isSavingFollowupSettings}
                    >
                        {isSavingFollowupSettings ? 'Зберігаю...' : 'Зберегти повідомлення'}
                    </button>
                </div>
            </div>
        )
    }

    return (
        <div>
            <div className="page-header">
                <h2>Автоповідомлення</h2>
                <p>Налаштуйте автоматичні повідомлення з текстом і файлами</p>
            </div>

            <div style={{ marginBottom: '24px' }}>
                <button className="btn btn-primary" onClick={toggleForm} disabled={isSaving}>
                    {showForm
                        ? '× Згорнути форму'
                        : hasCreateDraft
                            ? '+ Додати автоповідомлення (є чернетка)'
                            : '+ Додати автоповідомлення'}
                </button>
            </div>

            {showForm && (
                <div className="card">
                    <div className="card-header" style={{ marginBottom: '16px', paddingBottom: '12px', borderBottom: '1px solid var(--border)' }}>
                        <h3 className="card-title" style={{ margin: 0 }}>Нове автоповідомлення</h3>
                        {createDraftRestored && (
                            <div className="draft-inline-notice">
                                <span>Відновлено чернетку</span>
                                <button type="button" className="draft-clear-link" onClick={() => resetForm(true)}>
                                    Очистити
                                </button>
                            </div>
                        )}
                    </div>

                    <div className="form-group">
                        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '6px' }}>
                            <label className="form-label" style={{ marginBottom: 0 }}>
                                Групи {selectedGroupsList.length > 0 ? `(вибрано: ${selectedGroupsList.length})` : '(можна обрати кілька)'}
                            </label>
                            {selectedGroupsList.length > 0 && (
                                <button type="button" className="draft-clear-link" onClick={clearAllPickerGroups}>
                                    Очистити вибір
                                </button>
                            )}
                        </div>
                        <div className="group-picker" ref={groupPickerRef}>
                            {selectedGroupsList.length > 0 && (
                                <div className="auto-selected-groups-chips">
                                    {selectedGroupsList.map(group => (
                                        <div key={group.id} className="group-picker-selected auto-group-chip">
                                            <GroupAvatar groupId={group.id} name={group.name} size={20} />
                                            <span>{group.name}</span>
                                            {group.category_name && <small>{group.category_name}</small>}
                                            <button type="button" onClick={() => removeSelectedPickerGroup(group.id)} aria-label={`Прибрати ${group.name}`}>×</button>
                                        </div>
                                    ))}
                                </div>
                            )}
                            <div className={`group-picker-control ${isGroupPickerOpen ? 'open' : ''}`} ref={groupPickerControlRef}>
                                <input
                                    type="text"
                                    className="group-picker-input"
                                    value={groupSearchQuery}
                                    placeholder={selectedGroupsList.length > 0 ? 'Додати ще групу...' : 'Пошук групи (можна обрати кілька)...'}
                                    onChange={(event) => {
                                        setGroupSearchQuery(event.target.value)
                                        setIsGroupPickerOpen(true)
                                    }}
                                    onFocus={() => setIsGroupPickerOpen(true)}
                                />
                                <button
                                    type="button"
                                    className="group-picker-toggle"
                                    onClick={() => setIsGroupPickerOpen(prev => !prev)}
                                    aria-label="Відкрити список груп"
                                >
                                    ▾
                                </button>
                            </div>
                            <FloatingPanel
                                open={isGroupPickerOpen}
                                anchorRef={groupPickerControlRef}
                                panelRef={groupPickerDropdownRef}
                                className="group-picker-dropdown"
                                matchWidth
                                maxHeight={320}
                                zIndex={11000}
                            >
                                    {filteredPickerGroups.length === 0 ? (
                                        <div className="group-picker-empty">Групи не знайдено</div>
                                    ) : (
                                        pickerGroupsByCategory.map(section => {
                                            const allSectionSelected = section.groups.every(g => selectedGroupIdSet.has(String(g.id)))
                                            return (
                                            <div className="group-picker-section" key={section.label}>
                                                <div className="group-picker-section-title auto-picker-section-head">
                                                    <span>{section.label}</span>
                                                    <button
                                                        type="button"
                                                        className="auto-picker-select-all"
                                                        onClick={() => selectCategoryPickerGroups(section.groups)}
                                                    >
                                                        {allSectionSelected ? 'Зняти всі' : `Обрати всі (${section.groups.length})`}
                                                    </button>
                                                </div>
                                                {section.groups.map(group => {
                                                    const isSelected = selectedGroupIdSet.has(String(group.id))
                                                    return (
                                                    <button
                                                        type="button"
                                                        key={group.id}
                                                        className={`group-picker-option ${isSelected ? 'selected' : ''}`}
                                                        onClick={() => togglePickerGroup(group)}
                                                    >
                                                        <span className="group-name-with-avatar">
                                                            <GroupAvatar groupId={group.id} name={group.name} size={24} />
                                                            <span>{isSelected ? '✓ ' : ''}{group.name}</span>
                                                        </span>
                                                        <small>
                                                            {[group.lesson_day, group.lesson_time].filter(Boolean).join(' · ') || 'Telegram група'}
                                                        </small>
                                                    </button>
                                                    )
                                                })}
                                            </div>
                                            )
                                        })
                                    )}
                            </FloatingPanel>
                        </div>
                    </div>
                    <MessageComposer
                        value={formData.message}
                        setValue={(nextMessage) => setFormData(prev => ({ ...prev, message: nextMessage }))}
                        context="auto_message"
                        onAlert={setAlert}
                        disabled={isSaving}
                        label={'\u0422\u0435\u043a\u0441\u0442 \u043f\u043e\u0432\u0456\u0434\u043e\u043c\u043b\u0435\u043d\u043d\u044f \u0442\u0430 \u0444\u0430\u0439\u043b\u0438'}
                        placeholder={'\u041d\u0430\u043f\u0440\u0438\u043a\u043b\u0430\u0434: \u0421\u043a\u043e\u0440\u043e \u0443\u0440\u043e\u043a! \u0410\u0431\u043e \u043f\u0435\u0440\u0435\u0442\u044f\u0433\u043d\u0456\u0442\u044c \u0444\u0430\u0439\u043b\u0438 \u0441\u044e\u0434\u0438...'}
                        rows={5}
                        editorRef={textareaRef}
                        fileInputRef={fileInputRef}
                        onFileSelect={handleFileSelect}
                        pasteFromClipboard={pasteFromClipboard}
                        onPaste={handlePaste}
                        dropZoneRef={dropZoneRef}
                        dragHandlers={dragHandlers}
                        isDragging={isDragging}
                        dropLabel={'\u0412\u0456\u0434\u043f\u0443\u0441\u0442\u0456\u0442\u044c \u0444\u0430\u0439\u043b\u0438 \u0442\u0443\u0442'}
                        files={formFiles}
                        selectedStickers={selectedStickers}
                        onAddSticker={addSticker}
                        onRemoveSticker={removeSticker}
                        onRemoveFile={(_, index) => removeFile(index)}
                        defaultFileStorage="import"
                        onOpenFileError={(text) => setAlert({ type: 'warning', text })}
                        beforeEditor={templates.length > 0 && (
                            <div className="template-insert-bar" style={{ marginBottom: '8px' }}>
                                <label>{'\u0428\u0430\u0431\u043b\u043e\u043d:'}</label>
                                <AppSelect
                                    value=""
                                    options={templates.map(t => ({ value: t.id, label: t.name }))}
                                    placeholder={'\u0412\u0438\u0431\u0440\u0430\u0442\u0438 \u0448\u0430\u0431\u043b\u043e\u043d \u0434\u043b\u044f \u0432\u0441\u0442\u0430\u0432\u043a\u0438...'}
                                    onChange={insertTemplate}
                                    ariaLabel={'\u0412\u0438\u0431\u0440\u0430\u0442\u0438 \u0448\u0430\u0431\u043b\u043e\u043d \u0434\u043b\u044f \u0432\u0441\u0442\u0430\u0432\u043a\u0438'}
                                />
                            </div>
                        )}
                    />

                    <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(180px, 1fr))', gap: '16px' }}>
                        <div className="form-group">
                            <label className="form-label">День відправки</label>
                            <AppSelect
                                value={formData.send_day}
                                options={DAYS}
                                onChange={(value) => setFormData({ ...formData, send_day: value })}
                                ariaLabel="День відправки"
                            />
                        </div>

                        <div className="form-group">
                            <label className="form-label">Час відправки</label>
                            <TimePicker
                                value={formData.send_time}
                                onChange={(value) => setFormData({ ...formData, send_time: value })}
                                ariaLabel="Час відправки"
                            />
                        </div>

                        <div className="form-group">
                            <label className="form-label">Кількість повторів</label>
                            <NumberStepper
                                min={0}
                                max={1000}
                                value={formData.repeat_count}
                                onChange={(value) => setFormData({ ...formData, repeat_count: value })}
                                ariaLabel="Кількість повторів"
                            />
                            <div style={{ fontSize: '0.85rem', color: 'var(--text-secondary)', marginTop: '6px' }}>
                                * Вкажіть <strong>0</strong> для постійної відправки без обмежень.
                            </div>
                        </div>
                    </div>

                    <div style={{ display: 'flex', alignItems: 'center', gap: '10px', flexWrap: 'wrap' }}>
                        <button
                            className="btn btn-success"
                            onClick={createAutoMessage}
                            disabled={isSaving}
                            aria-busy={isSaving}
                        >
                            {isSaving
                                ? 'Зберігаю...'
                                : selectedGroupsList.length > 1
                                    ? `Зберегти для ${selectedGroupsList.length} груп`
                                    : 'Зберегти'}
                        </button>
                        <button
                            type="button"
                            className="btn btn-secondary"
                            onClick={() => {
                                resetForm(true)
                                setShowForm(false)
                            }}
                            disabled={isSaving}
                        >
                            Скасувати
                        </button>
                    </div>
                </div>
            )}

            <div className="card">
                <div className="auto-list-header">
                    <h3 className="card-title" style={{ margin: 0 }}>
                        Список автоповідомлень
                        {autoMessages.length > 0 && (
                            <span className="auto-list-count">
                                {hasActiveListFilters
                                    ? ` (${filteredAutoMessages.length} з ${autoMessages.length})`
                                    : ` (${autoMessages.length})`}
                            </span>
                        )}
                    </h3>
                </div>

                {autoMessages.length > 0 && (
                    <div className="auto-list-filters">
                        <input
                            type="text"
                            className="form-input auto-filter-search"
                            placeholder="Пошук за групою або текстом…"
                            value={listSearchQuery}
                            onChange={(event) => setListSearchQuery(event.target.value)}
                        />
                        <div className="auto-filter-day">
                            <AppSelect
                                value={listDayFilter}
                                options={[{ value: 'all', label: 'Усі дні' }, ...DAYS]}
                                onChange={setListDayFilter}
                                ariaLabel="Фільтр за днем тижня"
                            />
                        </div>
                        <div className="auto-status-tabs" role="group" aria-label="Фільтр за статусом">
                            {[
                                { id: 'all', label: 'Усі' },
                                { id: 'active', label: 'Активні' },
                                { id: 'paused', label: 'На паузі' },
                            ].map(tab => (
                                <button
                                    key={tab.id}
                                    type="button"
                                    className={`auto-status-tab ${listStatusFilter === tab.id ? 'active' : ''}`}
                                    onClick={() => setListStatusFilter(tab.id)}
                                >
                                    {tab.label}
                                </button>
                            ))}
                        </div>
                        {hasActiveListFilters && (
                            <button
                                type="button"
                                className="btn btn-secondary btn-sm"
                                onClick={() => {
                                    setListSearchQuery('')
                                    setListDayFilter('all')
                                    setListStatusFilter('all')
                                }}
                            >
                                Скинути
                            </button>
                        )}
                    </div>
                )}

                {focusedMessage && !loading && !autoMessages.some(msg => String(msg.id) === focusedMessage) && <p role="status">
                    Повідомлення зі сповіщення вже видалено або завершило свою роботу.
                </p>}

                {loading ? (
                    <div className="loader"><div className="spinner"></div></div>
                ) : autoMessages.length === 0 ? (
                    <div className="empty-state">
                        <p>Автоповідомлень немає. Створіть перше!</p>
                    </div>
                ) : filteredAutoMessages.length === 0 ? (
                    <div className="empty-state">
                        <p>За вибраними фільтрами автоповідомлень не знайдено.</p>
                    </div>
                ) : (
                    <div className="table-container">
                        <table className="table">
                            <thead>
                                <tr>
                                    <th>Група</th>
                                    <th>Повідомлення</th>
                                    <th>Вкладення</th>
                                    <th>День</th>
                                    <th>Час</th>
                                    <th>Повтори</th>
                                    <th>Статус</th>
                                    <th>Дії</th>
                                </tr>
                            </thead>
                            <tbody>
                                {filteredAutoMessages.map(msg => {
                                    const isEditing = editingId === msg.id
                                    const isFollowup = msg.source === 'parent_report_absent_followup' || msg.source === 'parent_report_followup'
                                    const followupType = msg.metadata?.type || (msg.source === 'parent_report_absent_followup' ? 'absent_followup' : '')
                                    const followupLabel = followupType === 'regular_followup' ? 'Нагадування' : 'Відпрацювання'
                                    return (
                                    <tr key={msg.id} id={`auto-message-${msg.id}`} tabIndex={-1}
                                        className={`${isFollowup ? 'auto-followup-row' : ''} ${String(msg.id) === focusedMessage ? 'notification-target' : ''}`}>
                                        <td>
                                            <strong>{getGroupName(msg.group_id)}</strong>
                                            {isFollowup && (
                                                <span className="auto-followup-badge">{followupLabel}</span>
                                            )}
                                            {isFollowup && msg.metadata?.absents && (
                                                <small className="auto-followup-meta">
                                                    🔔 {msg.metadata.absents}
                                                </small>
                                            )}
                                            {isFollowup && followupType === 'regular_followup' && msg.metadata?.next_lesson_day && (
                                                <small className="auto-followup-meta">
                                                    🔔 {msg.metadata.next_lesson_day} о {msg.metadata.next_lesson_time}
                                                </small>
                                            )}
                                        </td>
                                        <td className="auto-message-text-cell">
                                            {isEditing ? (
                                                <textarea
                                                    className="form-textarea auto-edit-textarea"
                                                    value={editDraft?.message || ''}
                                                    onChange={(event) => setEditDraft(prev => ({ ...(prev || {}), message: event.target.value }))}
                                                    rows={6}
                                                />
                                            ) : (
                                                <div className="auto-message-preview">
                                                    {msg.message || <span style={{ color: 'var(--text-secondary)' }}>Без тексту</span>}
                                                </div>
                                            )}
                                        </td>
                                        <td style={{ minWidth: '220px' }}>
                                            {(msg.files && msg.files.length > 0) || (msg.stickers && msg.stickers.length > 0) ? (
                                                <div className="template-files" style={{ marginTop: 0 }}>
                                                    {(msg.files || []).map(file => (
                                                        <FilePreviewChip
                                                            key={file.id}
                                                            file={{ ...file, storage: 'auto' }}
                                                            defaultStorage="auto"
                                                            compact
                                                            removable={false}
                                                            onOpenError={(text) => setAlert({ type: 'warning', text })}
                                                        />
                                                    ))}
                                                    {(msg.stickers || []).map((sticker, index) => {
                                                        const stickerKey = sticker.file_id || `${sticker.pack_short_name || ''}:${sticker.document_id || sticker.id || index}`
                                                        return (
                                                            <span key={stickerKey} className="history-sticker-chip" title="Наліпка">
                                                                <StickerPreview sticker={sticker} />
                                                            </span>
                                                        )
                                                    })}
                                                </div>
                                            ) : (
                                                <span style={{ color: 'var(--text-secondary)' }}>-</span>
                                            )}
                                        </td>
                                        <td>
                                            {isEditing ? (
                                                <AppSelect
                                                    value={editDraft?.send_day || msg.send_day}
                                                    options={DAYS}
                                                    onChange={(value) => setEditDraft(prev => ({ ...(prev || {}), send_day: value }))}
                                                    ariaLabel="День відправки"
                                                />
                                            ) : getDayLabel(msg.send_day)}
                                        </td>
                                        <td>
                                            {isEditing ? (
                                                <TimePicker
                                                    value={editDraft?.send_time || msg.send_time}
                                                    onChange={(value) => setEditDraft(prev => ({ ...(prev || {}), send_time: value }))}
                                                    ariaLabel="Час відправки"
                                                />
                                            ) : msg.send_time}
                                        </td>
                                        <td>
                                            {isEditing ? (
                                                <NumberStepper
                                                    min={0}
                                                    max={1000}
                                                    value={editDraft?.repeat_count ?? msg.repeat_count}
                                                    onChange={(value) => setEditDraft(prev => ({ ...(prev || {}), repeat_count: value }))}
                                                    ariaLabel="Кількість повторів"
                                                />
                                            ) : msg.repeat_count === 0
                                                ? <span style={{ color: 'var(--success)', fontWeight: 'bold' }}>Безкінечно ({msg.sent_count})</span>
                                                : `${msg.sent_count} / ${msg.repeat_count}`
                                            }
                                        </td>
                                        <td>
                                            <span className={`badge ${msg.is_active ? 'badge-success' : 'badge-danger'}`}>
                                                {msg.is_active ? 'Активне' : 'Вимкнено'}
                                            </span>
                                        </td>
                                        <td>
                                            <div className="btn-group">
                                                {isEditing ? (
                                                    <>
                                                        <button
                                                            className="btn btn-primary btn-sm"
                                                            onClick={() => saveAutoMessageEdit(msg.id)}
                                                        >
                                                            Зберегти
                                                        </button>
                                                        <button
                                                            className="btn btn-secondary btn-sm"
                                                            onClick={cancelEditAutoMessage}
                                                        >
                                                            Скасувати
                                                        </button>
                                                    </>
                                                ) : (
                                                    <>
                                                        <button
                                                            className="btn btn-secondary btn-sm"
                                                            onClick={() => startEditAutoMessage(msg)}
                                                            title="Редагувати"
                                                        >
                                                            ✎
                                                        </button>
                                                        <button
                                                            className="btn btn-secondary btn-sm"
                                                            onClick={() => duplicateAutoMessage(msg)}
                                                            title="Дублювати на іншу групу"
                                                        >
                                                            ⧉
                                                        </button>
                                                        <button
                                                            className="btn btn-secondary btn-sm"
                                                            onClick={() => toggleAutoMessage(msg.id)}
                                                            title={msg.is_active ? 'Стоп' : 'Запустити'}
                                                        >
                                                            {isFollowup
                                                                ? (msg.is_active ? 'Стоп' : 'Запустити')
                                                                : (msg.is_active ? '⏸' : '▶')}
                                                        </button>
                                                        <button
                                                            className="btn btn-danger btn-sm auto-delete-button"
                                                            onClick={() => deleteAutoMessage(msg.id)}
                                                            title="Видалити"
                                                            aria-label="Видалити"
                                                        >
                                                            <TrashIcon />
                                                        </button>
                                                    </>
                                                )}
                                            </div>
                                        </td>
                                    </tr>
                                    )
                                })}
                            </tbody>
                        </table>
                    </div>
                )}
            </div>

            {renderFollowupSettingsCard()}
        </div>
    )
}

export default AutoMessages
