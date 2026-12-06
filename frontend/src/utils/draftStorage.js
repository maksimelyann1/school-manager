// Утиліта безпечного автозбереження чернеток у localStorage з терміном придатності

const DRAFT_PREFIX = 'school_manager_draft:'
const DEFAULT_TTL_MS = 7 * 24 * 60 * 60 * 1000

const fullKey = (key) => `${DRAFT_PREFIX}${key}`

export function readDraft(key, maxAgeMs = DEFAULT_TTL_MS) {
    try {
        const raw = localStorage.getItem(fullKey(key))
        if (!raw) return null
        const parsed = JSON.parse(raw)
        if (!parsed || typeof parsed !== 'object') return null
        if (parsed.savedAt && Date.now() - Number(parsed.savedAt) > maxAgeMs) {
            localStorage.removeItem(fullKey(key))
            return null
        }
        return parsed.data ?? null
    } catch (_) {
        return null
    }
}

export function writeDraft(key, data) {
    try {
        localStorage.setItem(
            fullKey(key),
            JSON.stringify({
                savedAt: Date.now(),
                data,
            })
        )
    } catch (_) {
        // Ігноруємо помилки квоти або приватного режиму браузера
    }
}

export function clearDraft(key) {
    try {
        localStorage.removeItem(fullKey(key))
    } catch (_) {
        // Ігноруємо помилки доступу до сховища
    }
}

export function hasDraft(key, maxAgeMs = DEFAULT_TTL_MS) {
    return readDraft(key, maxAgeMs) !== null
}
