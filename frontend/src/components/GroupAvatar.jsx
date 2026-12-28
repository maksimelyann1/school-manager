import { useEffect, useMemo, useState } from 'react'
import { API_URL } from '../api/client'

const AVATAR_VERSION_STORAGE_KEY = 'group_avatar_version'
const AVATAR_REFRESH_EVENT = 'group-avatars-refreshed'

// Палітра градієнтів у стилі Telegram для груп без власного фото
const AVATAR_GRADIENTS = [
    ['#6366f1', '#8b5cf6'],
    ['#0ea5e9', '#2563eb'],
    ['#10b981', '#059669'],
    ['#f59e0b', '#ea580c'],
    ['#ec4899', '#db2777'],
    ['#14b8a6', '#0d9488'],
    ['#8b5cf6', '#d946ef'],
]

function readAvatarVersion() {
    try {
        return window.localStorage.getItem(AVATAR_VERSION_STORAGE_KEY) || ''
    } catch {
        return ''
    }
}

// Сповіщає всі відкриті компоненти про оновлення кешу аватарок
export function notifyGroupAvatarsRefreshed(version) {
    const next = String(version || Date.now())
    try {
        window.localStorage.setItem(AVATAR_VERSION_STORAGE_KEY, next)
    } catch {
        // Ігноруємо обмеження localStorage
    }
    window.dispatchEvent(new CustomEvent(AVATAR_REFRESH_EVENT, { detail: next }))
}

function extractInitials(name) {
    const cleaned = String(name || '')
        .replace(/[\p{Emoji_Presentation}\p{Extended_Pictographic}]/gu, ' ')
        .replace(/[_\-–—|/\\.,:;()[\]{}]+/g, ' ')
        .trim()
    if (!cleaned) return '?'
    const parts = cleaned.split(/\s+/).filter(Boolean)
    if (parts.length >= 2) {
        return `${parts[0][0]}${parts[1][0]}`.toUpperCase()
    }
    return parts[0].slice(0, 2).toUpperCase()
}

function pickGradient(seed) {
    const str = String(seed || '')
    let hash = 0
    for (let i = 0; i < str.length; i += 1) {
        hash = ((hash << 5) - hash + str.charCodeAt(i)) | 0
    }
    const [from, to] = AVATAR_GRADIENTS[Math.abs(hash) % AVATAR_GRADIENTS.length]
    return `linear-gradient(135deg, ${from}, ${to})`
}

// Кругла аватарка Telegram-групи з постійним локальним кешем і кольоровим fallback-кружечком
export default function GroupAvatar({ groupId, name = '', size = 34, className = '' }) {
    const [failed, setFailed] = useState(false)
    const [loaded, setLoaded] = useState(false)
    const [version, setVersion] = useState(() => readAvatarVersion())

    useEffect(() => {
        const onRefreshed = (event) => {
            setVersion(String(event?.detail || readAvatarVersion() || Date.now()))
            setFailed(false)
            setLoaded(false)
        }
        window.addEventListener(AVATAR_REFRESH_EVENT, onRefreshed)
        return () => window.removeEventListener(AVATAR_REFRESH_EVENT, onRefreshed)
    }, [])

    useEffect(() => {
        setFailed(false)
        setLoaded(false)
    }, [groupId, version])

    const initials = useMemo(() => extractInitials(name), [name])
    const gradient = useMemo(() => pickGradient(groupId || name), [groupId, name])
    const canLoadImage = Boolean(groupId) && !failed
    const avatarSrc = canLoadImage
        ? `${API_URL}/groups/${groupId}/avatar${version ? `?v=${encodeURIComponent(version)}` : ''}`
        : ''

    return (
        <span
            className={`group-avatar ${className}`.trim()}
            style={{
                width: `${size}px`,
                height: `${size}px`,
                background: gradient,
                fontSize: `${Math.max(10, Math.round(size * 0.36))}px`,
            }}
            aria-hidden="true"
        >
            {(!canLoadImage || !loaded) && (
                <span className="group-avatar-initials">{initials}</span>
            )}
            {canLoadImage && (
                <img
                    className={`group-avatar-img ${loaded ? 'is-loaded' : ''}`}
                    src={avatarSrc}
                    alt=""
                    loading="lazy"
                    decoding="async"
                    onLoad={() => setLoaded(true)}
                    onError={() => setFailed(true)}
                />
            )}
        </span>
    )
}
