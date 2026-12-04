import { createContext, useContext, useEffect, useState } from 'react'
import { API_URL } from '../api/client'
import { startStartupStatusPolling } from '../utils/startupStatusPolling'

const StartupStatusContext = createContext({ progress: null, unavailable: false })

export const useStartupStatus = () => useContext(StartupStatusContext)

export default function StartupStatusProvider({ children }) {
    const [progress, setProgress] = useState(null)
    const [unavailable, setUnavailable] = useState(false)

    useEffect(() => {
        return startStartupStatusPolling({
            read: async signal => {
                const response = await fetch(`${API_URL}/startup`, { signal })
                if (!response.ok) throw new Error('Startup status unavailable')
                return response.json()
            },
            onProgress: setProgress,
            onUnavailable: setUnavailable,
            onServiceDone: service => window.dispatchEvent(new CustomEvent('startup-sync-complete', { detail: { service } })),
        })
    }, [])

    return (
        <StartupStatusContext.Provider value={{ progress, unavailable }}>
            {children}
        </StartupStatusContext.Provider>
    )
}
