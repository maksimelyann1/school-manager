import test from 'node:test'
import assert from 'node:assert/strict'
import { startStartupStatusPolling } from '../frontend/src/utils/startupStatusPolling.js'

function environment(read) {
    const windowObject = new EventTarget()
    const documentObject = new EventTarget()
    documentObject.hidden = false
    const timers = new Map()
    let timerId = 0
    windowObject.setTimeout = (callback, delay) => {
        timers.set(++timerId, { callback, delay })
        return timerId
    }
    windowObject.clearTimeout = id => timers.delete(id)
    const updates = [], unavailable = [], completed = []
    const stop = startStartupStatusPolling({ read, windowObject, documentObject,
        onProgress: data => updates.push(data), onUnavailable: value => unavailable.push(value),
        onServiceDone: service => completed.push(service) })
    const runTimer = async delay => {
        const entry = [...timers].find(([, timer]) => timer.delay === delay)
        assert.ok(entry, `Expected a ${delay}ms timer`)
        timers.delete(entry[0])
        await entry[1].callback()
    }
    return { windowObject, documentObject, updates, unavailable, completed, timers, runTimer, stop }
}

const state = value => ({ finished: true, steps: { logika: { state: value, message: value } } })
const flush = () => new Promise(resolve => setImmediate(resolve))

test('finished startup error keeps polling and later successful sync clears the error', async () => {
    let current = state('error')
    const poller = environment(async () => current)
    await flush()
    assert.equal(poller.updates.at(-1).steps.logika.state, 'error')
    current = state('done')
    await poller.runTimer(15000)
    assert.equal(poller.updates.at(-1).steps.logika.state, 'done')
    assert.deepEqual(poller.completed, ['logika'])
    await poller.runTimer(15000)
    assert.deepEqual(poller.completed, ['logika'])
    current = state('error')
    await poller.runTimer(15000)
    current = state('done')
    await poller.runTimer(15000)
    assert.deepEqual(poller.completed, ['logika', 'logika'])
    poller.stop()
})

test('online, focus and visible events refresh after startup without inventing success', async () => {
    let reads = 0
    let current = state('error')
    const poller = environment(async () => { reads++; return current })
    await flush()
    poller.windowObject.dispatchEvent(new Event('online'))
    await flush()
    assert.equal(poller.updates.at(-1).steps.logika.state, 'error')
    current = state('done')
    poller.windowObject.dispatchEvent(new Event('focus'))
    await flush()
    assert.equal(poller.updates.at(-1).steps.logika.state, 'done')
    poller.documentObject.hidden = true
    poller.documentObject.dispatchEvent(new Event('visibilitychange'))
    await flush()
    assert.equal(reads, 3)
    poller.documentObject.hidden = false
    poller.documentObject.dispatchEvent(new Event('visibilitychange'))
    await flush()
    assert.equal(reads, 4)
    poller.stop()
    poller.windowObject.dispatchEvent(new Event('online'))
    await flush()
    assert.equal(reads, 4)
    assert.equal(poller.timers.size, 0)
})

test('offline failures recover on next confirmed response and cleanup aborts a hanging request', async () => {
    let online = false
    const poller = environment(async () => {
        if (!online) throw new Error('offline')
        return state('done')
    })
    await flush()
    await poller.runTimer(1000)
    await poller.runTimer(1000)
    assert.equal(poller.unavailable.at(-1), true)
    online = true
    poller.windowObject.dispatchEvent(new Event('online'))
    await flush()
    assert.equal(poller.unavailable.at(-1), false)
    assert.equal(poller.updates.at(-1).steps.logika.state, 'done')
    poller.stop()

    let signal
    const pending = environment(requestSignal => {
        signal = requestSignal
        return new Promise((resolve, reject) => requestSignal.addEventListener('abort', () => reject(new Error('aborted'))))
    })
    pending.stop()
    await flush()
    assert.equal(signal.aborted, true)
    assert.equal(pending.updates.length, 0)
    assert.equal(pending.unavailable.length, 0)
    assert.equal(pending.timers.size, 0)
})

test('request deadline retries without overlapping requests when online events arrive', async () => {
    let calls = 0
    const poller = environment(signal => {
        calls++
        return new Promise((resolve, reject) => signal.addEventListener('abort', () => reject(new Error('timeout'))))
    })
    poller.windowObject.dispatchEvent(new Event('online'))
    poller.windowObject.dispatchEvent(new Event('focus'))
    assert.equal(calls, 1)
    await poller.runTimer(10000)
    await flush()
    const retry = poller.runTimer(0)
    assert.equal(calls, 2)
    poller.stop()
    await retry
    await flush()
})
