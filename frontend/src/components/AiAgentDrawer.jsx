import { useCallback, useEffect, useRef, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { api } from '../api/client'
import { useToast } from './ToastProvider'
import { writeClipboardTextSafely } from '../utils/fileInputs'
import { announceChange } from '../widgets/bridge'
import './AiAgentDrawer.css'

const WIDE_STORAGE_KEY = 'school-manager.ai-agent-wide'
const ACTIVE_CHAT_STORAGE_KEY = 'school-manager.ai-agent-chat-id'

const QUICK_PROMPTS = [
    'Які в мене сьогодні уроки?',
    'Хто зараз відсутній на поточному уроці?',
    'Перевір невідправлені звіти батькам',
    'Що заплановано в календарі на цей тиждень?',
    'Покажи відкладені повідомлення в Telegram',
]

// Безпечний рендеринг простого жирного тексту (**...** або <b>...</b>) без dangerouslySetInnerHTML
function renderFormattedLine(line, lineIdx) {
    const tokens = []
    const regex = /\*\*(.+?)\*\*|<b>(.+?)<\/b>|<u>(.+?)<\/u>|`([^`]+)`/gi
    let lastIndex = 0
    let match
    let keyIdx = 0
    while ((match = regex.exec(line)) !== null) {
        if (match.index > lastIndex) {
            tokens.push(line.slice(lastIndex, match.index))
        }
        if (match[1] !== undefined || match[2] !== undefined) {
            tokens.push(<strong key={`b-${lineIdx}-${keyIdx++}`}>{match[1] ?? match[2]}</strong>)
        } else if (match[3] !== undefined) {
            tokens.push(<u key={`u-${lineIdx}-${keyIdx++}`}>{match[3]}</u>)
        } else if (match[4] !== undefined) {
            tokens.push(<code key={`c-${lineIdx}-${keyIdx++}`} className="ai-agent-inline-code">{match[4]}</code>)
        }
        lastIndex = regex.lastIndex
    }
    if (lastIndex < line.length) {
        tokens.push(line.slice(lastIndex))
    }
    return tokens.length > 0 ? tokens : '\u00A0'
}

function AgentMessageText({ text }) {
    const lines = String(text || '').split('\n')
    return (
        <div className="ai-agent-text">
            {lines.map((line, idx) => (
                <div key={idx} className={line.trim() === '' ? 'ai-agent-spacer' : 'ai-agent-line'}>
                    {renderFormattedLine(line, idx)}
                </div>
            ))}
        </div>
    )
}

const EDITABLE_TEXT_ACTION_TYPES = new Set([
    'send_telegram',
    'update_scheduled',
    'create_auto_message',
])

const EDITABLE_SCHEDULE_ACTION_TYPES = new Set([
    'send_telegram',
    'update_scheduled',
])

const ACTION_STATUS_LABELS = {
    pending: 'Очікує підтвердження',
    confirmed: 'Виконано',
    cancelled: 'Скасовано',
    failed: 'Помилка',
}

export default function AiAgentDrawer() {
    const navigate = useNavigate()
    const { showToast } = useToast()

    const [open, setOpen] = useState(false)
    const [wide, setWide] = useState(() => {
        try { return localStorage.getItem(WIDE_STORAGE_KEY) === 'true' } catch { return false }
    })
    const [status, setStatus] = useState({ configured: true, model: 'gemini-2.5-flash', models: [] })
    const [chats, setChats] = useState([])
    const [activeChatId, setActiveChatId] = useState(() => {
        try {
            const raw = Number(localStorage.getItem(ACTIVE_CHAT_STORAGE_KEY))
            return Number.isFinite(raw) && raw > 0 ? raw : null
        } catch {
            return null
        }
    })
    const [messages, setMessages] = useState([])
    const [pendingActions, setPendingActions] = useState([])
    const [showHistory, setShowHistory] = useState(false)
    const [inputText, setInputText] = useState('')
    const [loadingChat, setLoadingChat] = useState(false)
    const [sending, setSending] = useState(false)
    const [busyActionId, setBusyActionId] = useState(null)
    const [actionDrafts, setActionDrafts] = useState({})
    const [copiedMsgId, setCopiedMsgId] = useState(null)

    const endRef = useRef(null)
    const inputRef = useRef(null)

    useEffect(() => {
        try { localStorage.setItem(WIDE_STORAGE_KEY, String(wide)) } catch (_) {}
    }, [wide])

    useEffect(() => {
        try {
            if (activeChatId) localStorage.setItem(ACTIVE_CHAT_STORAGE_KEY, String(activeChatId))
            else localStorage.removeItem(ACTIVE_CHAT_STORAGE_KEY)
        } catch (_) {}
    }, [activeChatId])

    // Гарячі клавіші: Alt+A відкриває/закриває панель, Esc закриває
    useEffect(() => {
        const onKeyDown = (event) => {
            if (event.altKey && !event.ctrlKey && !event.metaKey && event.code === 'KeyA') {
                event.preventDefault()
                setOpen(prev => !prev)
                return
            }
            if (event.key === 'Escape' && open) {
                if (showHistory) {
                    setShowHistory(false)
                } else {
                    setOpen(false)
                }
            }
        }
        window.addEventListener('keydown', onKeyDown)
        return () => window.removeEventListener('keydown', onKeyDown)
    }, [open, showHistory])

    const scrollToBottom = useCallback(() => {
        window.requestAnimationFrame(() => {
            endRef.current?.scrollIntoView({ behavior: 'smooth', block: 'end' })
        })
    }, [])

    const loadChatDetails = useCallback(async (chatId) => {
        setLoadingChat(true)
        try {
            const data = await api.get(`/ai-agent/chats/${chatId}`)
            setActiveChatId(data.chat.id)
            setMessages(Array.isArray(data.messages) ? data.messages : [])
            setPendingActions(Array.isArray(data.pending_actions) ? data.pending_actions : [])
            setActionDrafts({})
            scrollToBottom()
        } catch (_) {
            setActiveChatId(null)
            setMessages([])
            setPendingActions([])
        } finally {
            setLoadingChat(false)
        }
    }, [scrollToBottom])

    const loadInitialData = useCallback(async () => {
        try {
            const [statusRes, chatsRes] = await Promise.all([
                api.get('/ai-agent/status'),
                api.get('/ai-agent/chats'),
            ])
            setStatus(statusRes)
            const list = Array.isArray(chatsRes?.chats) ? chatsRes.chats : []
            setChats(list)
            if (list.length > 0) {
                const target = list.find(c => c.id === activeChatId) || list[0]
                await loadChatDetails(target.id)
            } else {
                setActiveChatId(null)
                setMessages([])
                setPendingActions([])
            }
        } catch (error) {
            showToast({ type: 'error', text: error.message || 'Не вдалося завантажити ШІ-агента' })
        }
    }, [activeChatId, loadChatDetails, showToast])

    // При відкритті панелі підтягуємо актуальний статус і історію
    useEffect(() => {
        if (!open) return
        void loadInitialData()
        window.setTimeout(() => inputRef.current?.focus(), 120)
    }, [open])

    const startNewChat = async () => {
        if (sending) return
        setShowHistory(false)
        try {
            const data = await api.post('/ai-agent/chats', {})
            setActiveChatId(data.chat.id)
            setMessages([])
            setPendingActions([])
            setActionDrafts({})
            setChats(prev => [data.chat, ...prev.filter(c => c.id !== data.chat.id)])
            window.setTimeout(() => inputRef.current?.focus(), 50)
        } catch (error) {
            showToast({ type: 'error', text: error.message || 'Не вдалося створити новий чат' })
        }
    }

    const deleteChat = async (chatId, event) => {
        event.stopPropagation()
        try {
            await api.delete(`/ai-agent/chats/${chatId}`)
            const remaining = chats.filter(c => c.id !== chatId)
            setChats(remaining)
            if (activeChatId === chatId) {
                if (remaining.length > 0) {
                    await loadChatDetails(remaining[0].id)
                } else {
                    setActiveChatId(null)
                    setMessages([])
                    setPendingActions([])
                }
            }
        } catch (error) {
            showToast({ type: 'error', text: error.message || 'Не вдалося видалити чат' })
        }
    }

    const changeModel = async (nextModel) => {
        setStatus(prev => ({ ...prev, model: nextModel }))
        try {
            await api.put('/ai-agent/model', { model: nextModel })
            showToast({ type: 'success', text: `Модель агента: ${nextModel}` })
        } catch (error) {
            showToast({ type: 'error', text: error.message || 'Не вдалося змінити модель' })
        }
    }

    const notifyUiRefresh = () => {
        announceChange()
        window.dispatchEvent(new Event('startup-sync-complete'))
    }

    const sendMessage = async (textOverride = null) => {
        const text = String(textOverride !== null ? textOverride : inputText).trim()
        if (!text || sending) return
        if (!status.configured) {
            showToast({ type: 'warning', text: 'Спочатку додайте Google AI API key у Налаштуваннях' })
            return
        }

        setSending(true)
        setShowHistory(false)
        if (textOverride === null) setInputText('')

        let targetChatId = activeChatId
        const optimisticId = `temp-${Date.now()}`
        setMessages(prev => [
            ...prev,
            { id: optimisticId, role: 'user', content: text, tool_calls: [], created_at: new Date().toISOString() },
        ])
        scrollToBottom()

        try {
            if (!targetChatId) {
                const created = await api.post('/ai-agent/chats', {})
                targetChatId = created.chat.id
                setActiveChatId(targetChatId)
                setChats(prev => [created.chat, ...prev])
            }

            const result = await api.post(`/ai-agent/chats/${targetChatId}/messages`, {
                message: text,
                model: status.model,
            })

            setMessages(prev => [
                ...prev.filter(m => m.id !== optimisticId),
                result.user_message,
                result.assistant_message,
            ])

            if (Array.isArray(result.pending_actions) && result.pending_actions.length > 0) {
                setPendingActions(prev => [...prev, ...result.pending_actions])
            }

            if (result.chat) {
                setChats(prev => [
                    {
                        ...result.chat,
                        pending_count: (result.pending_actions?.length || 0),
                    },
                    ...prev.filter(c => c.id !== result.chat.id),
                ])
            }

            if (result.mutated) {
                notifyUiRefresh()
            }
            scrollToBottom()
        } catch (error) {
            setMessages(prev => prev.filter(m => m.id !== optimisticId))
            if (textOverride === null) setInputText(text)
            showToast({ type: 'error', text: error.message || 'Помилка відповіді ШІ-агента' })
        } finally {
            setSending(false)
            window.setTimeout(() => inputRef.current?.focus(), 60)
        }
    }

    const updateActionDraft = (actionId, field, value) => {
        setActionDrafts(prev => ({
            ...prev,
            [actionId]: { ...(prev[actionId] || {}), [field]: value },
        }))
    }

    const confirmAction = async (action) => {
        if (busyActionId !== null) return
        setBusyActionId(action.id)
        try {
            const draft = actionDrafts[action.id] || {}
            const payload = {}
            if (EDITABLE_TEXT_ACTION_TYPES.has(action.action_type) && draft.message !== undefined) {
                payload.message = draft.message
            }
            if (EDITABLE_SCHEDULE_ACTION_TYPES.has(action.action_type) && draft.schedule_date !== undefined) {
                payload.schedule_date = draft.schedule_date
            }
            const res = await api.post(`/ai-agent/actions/${action.id}/confirm`, payload)
            setPendingActions(prev => prev.map(item => (item.id === action.id ? res.action : item)))
            showToast({ type: 'success', text: res.action?.result_text || 'Дію виконано!' })
            notifyUiRefresh()
        } catch (error) {
            showToast({ type: 'error', text: error.message || 'Не вдалося виконати дію' })
            if (activeChatId) void loadChatDetails(activeChatId)
        } finally {
            setBusyActionId(null)
        }
    }

    const cancelAction = async (action) => {
        if (busyActionId !== null) return
        setBusyActionId(action.id)
        try {
            const res = await api.post(`/ai-agent/actions/${action.id}/cancel`, {})
            setPendingActions(prev => prev.map(item => (item.id === action.id ? res.action : item)))
            showToast({ type: 'info', text: 'Дію скасовано' })
        } catch (error) {
            showToast({ type: 'error', text: error.message || 'Не вдалося скасувати дію' })
        } finally {
            setBusyActionId(null)
        }
    }

    const copyAssistantMessage = async (msg) => {
        const ok = await writeClipboardTextSafely(msg.content)
        if (ok) {
            setCopiedMsgId(msg.id)
            window.setTimeout(() => setCopiedMsgId(prev => (prev === msg.id ? null : prev)), 1600)
        }
    }

    const openPendingCount = pendingActions.filter(a => a.status === 'pending').length

    return (
        <>
            {!open && (
                <button
                    type="button"
                    className="ai-agent-fab"
                    onClick={() => setOpen(true)}
                    title="Відкрити ШІ-агента (Alt+A)"
                    aria-label="Відкрити ШІ-агента"
                >
                    <span className="ai-agent-fab-spark" aria-hidden="true">✦</span>
                    <span>ШІ-агент</span>
                    {openPendingCount > 0 && (
                        <span className="ai-agent-fab-badge">{openPendingCount}</span>
                    )}
                </button>
            )}

            {open && (
                <aside
                    className={`ai-agent-drawer ${wide ? 'is-wide' : ''}`}
                    role="complementary"
                    aria-label="ШІ-агент School Manager"
                >
                    {/* Шапка панелі */}
                    <header className="ai-agent-header">
                        <div className="ai-agent-title-group">
                            <span className="ai-agent-logo-dot" aria-hidden="true">✦</span>
                            <div>
                                <h3 className="ai-agent-title">ШІ-агент</h3>
                                <select
                                    className="ai-agent-model-select"
                                    value={status.model}
                                    onChange={(e) => changeModel(e.target.value)}
                                    disabled={sending}
                                    aria-label="Модель Google AI"
                                    title="Обрати модель Gemini"
                                >
                                    {(status.models?.length ? status.models : [{ value: status.model, label: status.model }]).map(item => (
                                        <option key={item.value} value={item.value}>{item.label}</option>
                                    ))}
                                </select>
                            </div>
                        </div>

                        <div className="ai-agent-header-actions">
                            <button
                                type="button"
                                className={`ai-agent-icon-btn ${showHistory ? 'is-active' : ''}`}
                                onClick={() => setShowHistory(prev => !prev)}
                                title="Історія чатів"
                                aria-label="Історія чатів"
                            >
                                🕘
                            </button>
                            <button
                                type="button"
                                className="ai-agent-icon-btn"
                                onClick={startNewChat}
                                disabled={sending}
                                title="Новий чат"
                                aria-label="Новий чат"
                            >
                                ＋
                            </button>
                            <button
                                type="button"
                                className="ai-agent-icon-btn"
                                onClick={() => setWide(prev => !prev)}
                                title={wide ? 'Зробити вужче' : 'Розгорнути ширше'}
                                aria-label={wide ? 'Зробити вужче' : 'Розгорнути ширше'}
                            >
                                {wide ? '⇥' : '⇤'}
                            </button>
                            <button
                                type="button"
                                className="ai-agent-icon-btn"
                                onClick={() => setOpen(false)}
                                title="Закрити (Esc)"
                                aria-label="Закрити панель ШІ-агента"
                            >
                                ✕
                            </button>
                        </div>
                    </header>

                    {/* Список минулих чатів */}
                    {showHistory && (
                        <div className="ai-agent-history-panel">
                            <div className="ai-agent-history-head">
                                <span>Історія розмов ({chats.length})</span>
                                <button type="button" className="btn btn-sm btn-primary" onClick={startNewChat}>
                                    + Новий чат
                                </button>
                            </div>
                            {chats.length === 0 ? (
                                <div className="ai-agent-history-empty">Поки що немає збережених чатів.</div>
                            ) : (
                                <div className="ai-agent-history-list">
                                    {chats.map(chat => (
                                        <div
                                            key={chat.id}
                                            className={`ai-agent-history-item ${chat.id === activeChatId ? 'is-active' : ''}`}
                                            role="button"
                                            tabIndex={0}
                                            onClick={() => {
                                                setShowHistory(false)
                                                void loadChatDetails(chat.id)
                                            }}
                                            onKeyDown={(e) => {
                                                if (e.key === 'Enter') {
                                                    setShowHistory(false)
                                                    void loadChatDetails(chat.id)
                                                }
                                            }}
                                        >
                                            <span className="ai-agent-history-title">{chat.title}</span>
                                            <button
                                                type="button"
                                                className="ai-agent-history-delete"
                                                onClick={(e) => deleteChat(chat.id, e)}
                                                title="Видалити чат"
                                                aria-label="Видалити чат"
                                            >
                                                ✕
                                            </button>
                                        </div>
                                    ))}
                                </div>
                            )}
                        </div>
                    )}

                    {/* Попередження про відсутній ключ */}
                    {!status.configured && (
                        <div className="ai-agent-setup-banner">
                            <div>
                                <strong>Потрібен Google AI API key</strong>
                                <p>Додайте ключ у Налаштуваннях, щоб ШІ-агент міг працювати з вашою програмою.</p>
                            </div>
                            <button
                                type="button"
                                className="btn btn-sm btn-primary"
                                onClick={() => {
                                    setOpen(false)
                                    navigate('/settings')
                                }}
                            >
                                У Налаштування
                            </button>
                        </div>
                    )}

                    {/* Стрічка чату */}
                    <div className="ai-agent-body">
                        {loadingChat ? (
                            <div className="ai-agent-loading">Завантажуємо діалог…</div>
                        ) : messages.length === 0 ? (
                            <div className="ai-agent-welcome">
                                <div className="ai-agent-welcome-badge">✦ Помічник School Manager</div>
                                <h4>Чим допомогти зараз?</h4>
                                <p>
                                    Я бачу ваші уроки Logika, календар, звіти, групи, шаблони та відкладені повідомлення.
                                    Важливі відправки в Telegram і видалення виконую тільки після вашого підтвердження.
                                </p>
                                <div className="ai-agent-quick-list">
                                    {QUICK_PROMPTS.map((prompt) => (
                                        <button
                                            key={prompt}
                                            type="button"
                                            className="ai-agent-quick-chip"
                                            disabled={sending || !status.configured}
                                            onClick={() => sendMessage(prompt)}
                                        >
                                            {prompt}
                                        </button>
                                    ))}
                                </div>
                            </div>
                        ) : (
                            <div className="ai-agent-messages">
                                {messages.map((msg) => (
                                    <div key={msg.id} className={`ai-agent-msg role-${msg.role}`}>
                                        {msg.role === 'assistant' && Array.isArray(msg.tool_calls) && msg.tool_calls.length > 0 && (
                                            <div className="ai-agent-steps">
                                                {msg.tool_calls.map((step, idx) => (
                                                    <span
                                                        key={`${msg.id}-step-${idx}`}
                                                        className={`ai-agent-step-chip ${step.ok ? 'ok' : 'err'}`}
                                                        title={step.error || step.tool}
                                                    >
                                                        {step.ok ? '✓' : '!'} {step.label}
                                                    </span>
                                                ))}
                                            </div>
                                        )}
                                        <div className="ai-agent-bubble">
                                            <AgentMessageText text={msg.content} />
                                            {msg.role === 'assistant' && msg.content && (
                                                <button
                                                    type="button"
                                                    className="ai-agent-copy-btn"
                                                    onClick={() => copyAssistantMessage(msg)}
                                                    title="Скопіювати відповідь"
                                                >
                                                    {copiedMsgId === msg.id ? '✓ Скопійовано' : '📋 Копіювати'}
                                                </button>
                                            )}
                                        </div>
                                    </div>
                                ))}

                                {/* Картки дій, що потребують підтвердження */}
                                {pendingActions.map((action) => {
                                    const isPending = action.status === 'pending'
                                    const isBusy = busyActionId === action.id
                                    const draft = actionDrafts[action.id] || {}
                                    const canEditText = EDITABLE_TEXT_ACTION_TYPES.has(action.action_type)
                                        && (action.payload?.message !== undefined)
                                    const canEditSchedule = EDITABLE_SCHEDULE_ACTION_TYPES.has(action.action_type)
                                        && (action.action_type === 'update_scheduled' || Boolean(action.payload?.schedule_date))
                                    const messageVal = draft.message !== undefined ? draft.message : (action.payload?.message || '')
                                    const schedVal = draft.schedule_date !== undefined ? draft.schedule_date : (action.payload?.schedule_date || '')

                                    return (
                                        <div key={`action-${action.id}`} className={`ai-agent-action-card status-${action.status}`}>
                                            <div className="ai-agent-action-head">
                                                <strong>{action.title}</strong>
                                                <span className={`ai-agent-action-status status-${action.status}`}>
                                                    {ACTION_STATUS_LABELS[action.status] || action.status}
                                                </span>
                                            </div>
                                            {action.summary && (
                                                <div className="ai-agent-action-summary">{action.summary}</div>
                                            )}
                                            {canEditSchedule && (
                                                <label className="ai-agent-action-field">
                                                    <span>Дата й час (Київ):</span>
                                                    <input
                                                        type="datetime-local"
                                                        className="form-input"
                                                        value={schedVal.slice(0, 16)}
                                                        disabled={!isPending || isBusy}
                                                        onChange={(e) => updateActionDraft(action.id, 'schedule_date', e.target.value)}
                                                    />
                                                </label>
                                            )}
                                            {canEditText && (
                                                <label className="ai-agent-action-field">
                                                    <span>Текст повідомлення {isPending ? '(можна підправити)' : ''}:</span>
                                                    <textarea
                                                        className="form-textarea ai-agent-action-textarea"
                                                        rows={Math.min(8, Math.max(3, messageVal.split('\n').length + 1))}
                                                        value={messageVal}
                                                        disabled={!isPending || isBusy}
                                                        onChange={(e) => updateActionDraft(action.id, 'message', e.target.value)}
                                                    />
                                                </label>
                                            )}
                                            {action.result_text && (
                                                <div className="ai-agent-action-result">{action.result_text}</div>
                                            )}
                                            {isPending && (
                                                <div className="ai-agent-action-buttons">
                                                    <button
                                                        type="button"
                                                        className="btn btn-primary btn-sm"
                                                        disabled={busyActionId !== null}
                                                        onClick={() => confirmAction(action)}
                                                    >
                                                        {isBusy ? 'Виконую…' : '✅ Підтвердити'}
                                                    </button>
                                                    <button
                                                        type="button"
                                                        className="btn btn-secondary btn-sm"
                                                        disabled={busyActionId !== null}
                                                        onClick={() => cancelAction(action)}
                                                    >
                                                        ✕ Скасувати
                                                    </button>
                                                </div>
                                            )}
                                        </div>
                                    )
                                })}

                                {sending && (
                                    <div className="ai-agent-thinking">
                                        <span className="spinner" style={{ width: 14, height: 14, borderWidth: 2 }} />
                                        <span>ШІ-агент перевіряє дані та готує відповідь…</span>
                                    </div>
                                )}
                                <div ref={endRef} />
                            </div>
                        )}
                    </div>

                    {/* Поле введення */}
                    <form
                        className="ai-agent-footer"
                        onSubmit={(e) => {
                            e.preventDefault()
                            void sendMessage()
                        }}
                    >
                        <textarea
                            ref={inputRef}
                            className="ai-agent-input"
                            rows={2}
                            placeholder={status.configured ? 'Напишіть задачу агенту… (Enter — надіслати)' : 'Додайте Google AI API key у Налаштуваннях…'}
                            value={inputText}
                            disabled={sending || !status.configured}
                            onChange={(e) => setInputText(e.target.value)}
                            onKeyDown={(e) => {
                                if (e.key === 'Enter' && !e.shiftKey) {
                                    e.preventDefault()
                                    void sendMessage()
                                }
                            }}
                        />
                        <button
                            type="submit"
                            className="btn btn-primary ai-agent-send-btn"
                            disabled={sending || !inputText.trim() || !status.configured}
                            title="Надіслати (Enter)"
                        >
                            {sending ? '…' : '➤'}
                        </button>
                    </form>
                </aside>
            )}
        </>
    )
}
