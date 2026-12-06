import SidebarIcon from './SidebarIcon'
import './RefreshButton.css'

export default function RefreshButton({ onClick, busy = false, disabled = false, iconOnly = false, title = 'Оновити' }) {
    return (
        <button
            type="button"
            className={`refresh-button ${iconOnly ? 'refresh-button--icon' : ''}`}
            onClick={onClick}
            disabled={disabled || busy}
            aria-busy={busy}
            aria-label={iconOnly ? title : undefined}
            title={iconOnly ? title : undefined}
        >
            <SidebarIcon name="refresh" />
            {!iconOnly && <span>Оновити</span>}
        </button>
    )
}
