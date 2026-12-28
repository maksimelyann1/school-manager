import { useCallback } from 'react'
import {
    clipboardHasPlainText,
    filesFromClipboardData,
    filesFromNavigatorClipboard,
    mediaUrlFromClipboardData,
    readClipboardTextSafely,
    toServerFile,
} from '../utils/fileInputs'

export function useClipboardFiles({
    appendFiles,
    importRemoteFile,
    insertText,
    showToast,
    includeText = true,
    useDesktopClipboard = true,
    defaultStorage = 'import',
    hintText = 'Буфер обміну порожній або не містить тексту чи підтримуваних файлів.',
    blockedText = 'Доступ до буфера заблоковано. Спробуйте Ctrl+V у полі тексту.'
} = {}) {
    const notify = useCallback((type, text) => {
        if (typeof showToast === 'function') showToast({ type, text })
    }, [showToast])

    const addFilesFromClipboardData = useCallback(async (clipboardData, preventDefault) => {
        // Якщо в буфері є звичайний текст (навіть із посиланнями чи HTML) — вставляємо саме текст, не файл
        if (clipboardHasPlainText(clipboardData)) {
            return false
        }

        const files = filesFromClipboardData(clipboardData)
        if (files.length > 0) {
            preventDefault?.()
            appendFiles?.(files)
            return true
        }

        // Тільки якщо тексту немає і скопійовано чистий медіа-тег (<img>/<video>)
        const mediaUrl = mediaUrlFromClipboardData(clipboardData)
        if (mediaUrl && importRemoteFile) {
            preventDefault?.()
            await importRemoteFile(mediaUrl)
            return true
        }

        return false
    }, [appendFiles, importRemoteFile])

    const pasteFromClipboard = useCallback(async (filesOnly = false, overrideInsertText = null) => {
        const textInserter = typeof overrideInsertText === 'function' ? overrideInsertText : insertText
        let hadPermissionError = false

        // 1. Десктопний Windows Clipboard (файли з Провідника або скріншот без тексту)
        if (useDesktopClipboard && window.pywebview?.api?.import_clipboard_files) {
            try {
                const result = await window.pywebview.api.import_clipboard_files(Boolean(filesOnly))
                const files = Array.isArray(result?.files) ? result.files : []
                if (files.length > 0) {
                    appendFiles?.(files.map(file => toServerFile(file, defaultStorage)))
                    return true
                }
            } catch (_) {
                // Продовжимо перевірку через браузерний Clipboard API / текст
            }
        }

        // 2. Текст із буфера (має пріоритет перед побічними картинками, коли користувач копіював текст)
        if (!filesOnly && includeText && typeof textInserter === 'function') {
            try {
                const text = await readClipboardTextSafely()
                if (text) {
                    textInserter(text)
                    return true
                }
            } catch (_) {
                hadPermissionError = true
            }
        }

        // 3. Зображення / PDF із браузерного navigator.clipboard.read()
        try {
            const files = await filesFromNavigatorClipboard()
            if (files.length > 0) {
                appendFiles?.(files)
                return true
            }
        } catch (_) {
            hadPermissionError = true
        }

        notify(hadPermissionError ? 'warning' : 'info', hadPermissionError ? blockedText : hintText)
        return false
    }, [appendFiles, blockedText, defaultStorage, hintText, includeText, insertText, notify, useDesktopClipboard])

    return {
        addFilesFromClipboardData,
        pasteFromClipboard
    }
}
