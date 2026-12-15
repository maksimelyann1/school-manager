import { useEffect, useMemo, useState } from 'react'
import { API_URL } from '../api/client'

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

// Кругла аватарка Telegram-групи з кешуванням і кольоровим fallback-кружечком
export default function GroupAvatar({ groupId, name = '', size = 34, className = '' }) {
    const [failed, setFailed] = useState(false)
    const [loaded, setLoaded] = useState(false)

    useEffect(() => {
        setFailed(false)
        setLoaded(false)
    }, [groupId])

    const initials = useMemo(() => extractInitials(name), [name])
    const gradient = useMemo(() => pickGradient(groupId || name), [groupId, name])
    const canLoadImage = Boolean(groupId) && !failed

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
                    src={`${API_URL}/groups/${groupId}/avatar`}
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
