export function startStartupStatusPolling({ read, onProgress, onUnavailable, onServiceDone,
    windowObject = window, documentObject = document }) {
    let stopped = false
    let timer
    let currentRequest
    let refreshRequested = false
    let failures = 0
    let finishedOnce = false
    const previousStates = new Map()

    const poll = async () => {
        if (stopped) return
        if (finishedOnce && documentObject.hidden) {
            windowObject.clearTimeout(timer)
            timer = windowObject.setTimeout(poll, 15000)
            return
        }
        if (currentRequest) {
            refreshRequested = true
            return
        }
        windowObject.clearTimeout(timer)
        const request = new AbortController()
        currentRequest = request
        const deadline = windowObject.setTimeout(() => request.abort(), 10000)
        let delay = 1000
        try {
            const data = await read(request.signal)
            if (stopped || request.signal.aborted) return
            if (!data || !data.steps || typeof data.steps !== 'object' || Array.isArray(data.steps)) {
                throw new Error('Invalid integration status')
            }
            onProgress(data)
            onUnavailable(false)
            failures = 0
            for (const [key, step] of Object.entries(data.steps)) {
                if (step.state === 'done' && previousStates.get(key) !== 'done') onServiceDone(key)
                previousStates.set(key, step.state)
            }
            if (data.finished) {
                finishedOnce = true
                delay = 15000
            }
        } catch {
            if (!stopped && ++failures >= 3) onUnavailable(true)
        } finally {
            windowObject.clearTimeout(deadline)
            currentRequest = null
            if (!stopped) {
                timer = windowObject.setTimeout(poll, refreshRequested ? 0 : delay)
                refreshRequested = false
            }
        }
    }
    const refresh = () => { void poll() }
    const visible = () => { if (!documentObject.hidden) refresh() }
    windowObject.addEventListener('online', refresh)
    windowObject.addEventListener('focus', refresh)
    documentObject.addEventListener('visibilitychange', visible)
    refresh()

    return () => {
        stopped = true
        currentRequest?.abort()
        windowObject.clearTimeout(timer)
        windowObject.removeEventListener('online', refresh)
        windowObject.removeEventListener('focus', refresh)
        documentObject.removeEventListener('visibilitychange', visible)
    }
}
