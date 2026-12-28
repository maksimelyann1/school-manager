export const isServerFile = (file) => file && file.source === 'server'

export const getFileName = (file) => (
    file?.name || file?.filename || file?.original_filename || 'file'
)

export const getFileType = (file) => (
    file?.type || file?.content_type || 'application/octet-stream'
)

export const toServerFile = (file, storage = 'import') => ({
    source: 'server',
    storage: file?.storage || storage,
    stored_filename: file?.stored_filename,
    name: file?.filename || file?.original_filename || file?.name || 'file',
    filename: file?.filename || file?.original_filename || file?.name || 'file',
    type: file?.type || file?.content_type || 'application/octet-stream',
    size: file?.size || 0,
    template_file_id: file?.id || file?.template_file_id || null
})

export const stickerKey = (sticker) => (
    sticker?.file_id || `${sticker?.pack_short_name || ''}:${sticker?.document_id || sticker?.id || ''}`
)

export function extractMediaUrlFromHtml(html) {
    if (!html || typeof DOMParser === 'undefined') return ''
    const doc = new DOMParser().parseFromString(html, 'text/html')
    // Якщо в HTML є реальний видимий текст — це текстовий фрагмент, а не окреме зображення
    const visibleText = (doc.body?.textContent || '').trim()
    if (visibleText) return ''
    const src = doc.querySelector('img, video, source')?.getAttribute('src') || ''
    return /^https?:\/\//i.test(src) ? src : ''
}

export function extractUrlFromHtml(html) {
    if (!html || typeof DOMParser === 'undefined') return ''
    const doc = new DOMParser().parseFromString(html, 'text/html')
    const mediaSrc = doc.querySelector('img, video, source')?.getAttribute('src') || ''
    if (/^https?:\/\//i.test(mediaSrc)) return mediaSrc
    const visibleText = (doc.body?.textContent || '').trim()
    if (visibleText) return ''
    const href = doc.querySelector('a')?.getAttribute('href') || ''
    return /^https?:\/\//i.test(href) ? href : ''
}

export function extractUrlFromText(text) {
    const trimmed = String(text || '').trim()
    if (!trimmed) return ''
    // Лише якщо весь рядок є чистим URL (наприклад, із text/uri-list при перетягуванні файлу), а не текстом повідомлення
    if (/^https?:\/\/[^\s"'<>]+$/i.test(trimmed)) return trimmed
    return ''
}

export function clipboardHasPlainText(clipboardData) {
    return Boolean(String(clipboardData?.getData?.('text/plain') || '').trim())
}

export function filesFromDataTransfer(dataTransfer) {
    return Array.from(dataTransfer?.files || []).filter(file => file.size > 0)
}

export function filesFromClipboardData(clipboardData) {
    const files = []
    for (const item of Array.from(clipboardData?.items || [])) {
        if (item.kind === 'file') {
            const file = item.getAsFile()
            if (file && file.size > 0) files.push(file)
        }
    }
    return files
}

export function urlFromTransferData(data) {
    return extractUrlFromHtml(data?.getData?.('text/html'))
        || extractUrlFromText(data?.getData?.('text/uri-list'))
}

export function mediaUrlFromClipboardData(clipboardData) {
    if (clipboardHasPlainText(clipboardData)) return ''
    return extractMediaUrlFromHtml(clipboardData?.getData?.('text/html'))
}

export async function readClipboardTextSafely() {
    if (globalThis.window?.pywebview?.api?.read_clipboard_text) {
        try {
            const result = await globalThis.window.pywebview.api.read_clipboard_text()
            if (typeof result?.text === 'string' && result.text.length > 0) {
                return result.text
            }
        } catch (_) {
            // Перейдемо до браузерного API нижче
        }
    }
    if (globalThis.navigator?.clipboard?.readText) {
        return await globalThis.navigator.clipboard.readText()
    }
    return ''
}

export async function writeClipboardTextSafely(text) {
    const value = String(text ?? '')
    if (!value) return false
    try {
        if (globalThis.navigator?.clipboard?.writeText) {
            await globalThis.navigator.clipboard.writeText(value)
            return true
        }
    } catch (_) {
        // Резервний спосіб для WebView2 без дозволу Clipboard API
    }
    try {
        const doc = globalThis.document
        if (!doc?.body) return false
        const area = doc.createElement('textarea')
        area.value = value
        area.setAttribute('readonly', '')
        area.style.position = 'fixed'
        area.style.opacity = '0'
        area.style.pointerEvents = 'none'
        doc.body.appendChild(area)
        area.select()
        const copied = doc.execCommand('copy')
        doc.body.removeChild(area)
        return Boolean(copied)
    } catch (_) {
        return false
    }
}

export async function filesFromNavigatorClipboard() {
    if (!navigator.clipboard?.read) return []

    const items = await navigator.clipboard.read()
    const files = []
    for (const item of items) {
        for (const type of item.types || []) {
            if (type.startsWith('image/') || type.startsWith('video/') || type === 'application/pdf') {
                const blob = await item.getType(type)
                const extension = type.split('/')[1]?.replace('jpeg', 'jpg') || 'bin'
                files.push(new File([blob], `clipboard_${Date.now()}.${extension}`, { type }))
                break
            }
        }
    }
    return files
}
