import test from 'node:test'
import assert from 'node:assert/strict'

import {
    clipboardHasPlainText,
    extractUrlFromText,
    filesFromClipboardData,
    mediaUrlFromClipboardData,
    readClipboardTextSafely,
    urlFromTransferData,
} from '../frontend/src/utils/fileInputs.js'

const makeTransfer = (values = {}, items = []) => ({
    getData: (type) => values[type] || '',
    items,
})

test('текст із посиланням розпізнається як текст, а не URL для імпорту файлу', () => {
    const text = 'Привіт! Урок сьогодні о 18:00, посилання: https://meet.google.com/abc-defg-hij'
    const transfer = makeTransfer({
        'text/plain': text,
        'text/html': `<p>Привіт! <a href="https://meet.google.com/abc-defg-hij">Урок</a></p>`,
    })

    assert.equal(clipboardHasPlainText(transfer), true)
    assert.equal(extractUrlFromText(text), '')
    assert.equal(mediaUrlFromClipboardData(transfer), '')
})

test('чистий URL у text/uri-list підтримується для drag-and-drop, але text/plain не перехоплюється', () => {
    const uriDrop = makeTransfer({ 'text/uri-list': 'https://example.com/slide.png' })
    assert.equal(urlFromTransferData(uriDrop), 'https://example.com/slide.png')

    const plainLinkPaste = makeTransfer({ 'text/plain': 'https://example.com/page' })
    assert.equal(clipboardHasPlainText(plainLinkPaste), true)
    assert.equal(mediaUrlFromClipboardData(plainLinkPaste), '')
})

test('filesFromClipboardData відбирає лише непорожні файли зі скріншота або провідника', () => {
    const validFile = { name: 'screenshot.png', size: 1024, type: 'image/png' }
    const emptyFile = { name: 'empty.png', size: 0, type: 'image/png' }
    const transfer = makeTransfer({}, [
        { kind: 'string', getAsFile: () => null },
        { kind: 'file', getAsFile: () => emptyFile },
        { kind: 'file', getAsFile: () => validFile },
    ])

    const files = filesFromClipboardData(transfer)
    assert.deepEqual(files, [validFile])
})

test('readClipboardTextSafely читає текст через pywebview API на десктопі з fallback на navigator.clipboard', async () => {
    const prevWindow = globalThis.window
    const prevNavigator = globalThis.navigator

    try {
        globalThis.window = {
            pywebview: {
                api: {
                    read_clipboard_text: async () => ({ text: 'Текст із Windows Clipboard' }),
                },
            },
        }
        assert.equal(await readClipboardTextSafely(), 'Текст із Windows Clipboard')

        globalThis.window = {}
        Object.defineProperty(globalThis, 'navigator', {
            configurable: true,
            value: {
                clipboard: {
                    readText: async () => 'Текст із браузерного буфера',
                },
            },
        })
        assert.equal(await readClipboardTextSafely(), 'Текст із браузерного буфера')
    } finally {
        globalThis.window = prevWindow
        if (prevNavigator !== undefined) {
            Object.defineProperty(globalThis, 'navigator', {
                configurable: true,
                value: prevNavigator,
            })
        }
    }
})
