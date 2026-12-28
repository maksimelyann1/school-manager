import React, { useState, useEffect, useRef } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import { API_URL } from '../api/client'
import GroupAvatar from '../components/GroupAvatar'
import IntegrationStatusCard from '../components/IntegrationStatusCard'
import RefreshButton from '../components/RefreshButton'
import { useToast } from '../components/ToastProvider'
import UpcomingBroadcastModal from '../components/UpcomingBroadcastModal'
import { stripTelegramFormatting } from '../utils/telegramFormatting'


export default function Dashboard() {
    const [stats, setStats] = useState(null);
    const [loading, setLoading] = useState(true);
    const navigate = useNavigate();
    const { showToast } = useToast();
    const [refreshing, setRefreshing] = useState(false);
    const refreshInFlight = useRef(false);
    // Обрана розсилка для перегляду або швидкого редагування в модальному вікні
    const [selectedBroadcast, setSelectedBroadcast] = useState(null);
    // Швидке інлайн-додавання учнів на відпрацювання прямо з блоку «Уроки сьогодні»
    const [editingMakeupLessonId, setEditingMakeupLessonId] = useState(null);
    const [makeupInputValue, setMakeupInputValue] = useState('');
    const [savingMakeup, setSavingMakeup] = useState(false);
    // Оперативна перевірка, хто з учнів зараз відсутній на поточному уроці
    const [liveAbsentLoadingId, setLiveAbsentLoadingId] = useState(null);
    const [liveAbsentData, setLiveAbsentData] = useState(null);
    const [liveAbsentText, setLiveAbsentText] = useState('');
    const [clockTick, setClockTick] = useState(() => Date.now());

    // Стан системи оновлень
    const [versionInfo, setVersionInfo] = useState(null);
    const [updateStatus, setUpdateStatus] = useState(null); // {status, progress, error}
    const [isDownloading, setIsDownloading] = useState(false);
    const progressIntervalRef = useRef(null);
    const updateStatusRef = useRef(null);

    useEffect(() => {
        updateStatusRef.current = updateStatus;
    }, [updateStatus]);

    const fetchStats = async () => {
        try {
            const response = await fetch(`${API_URL}/dashboard/stats`);
            const data = await response.json();
            setStats(data);
        } catch (error) {
            console.error("Помилка завантаження статистики:", error);
        } finally {
            setLoading(false);
        }
    };

    const fetchVersion = async () => {
        try {
            const response = await fetch(`${API_URL}/system/version`);
            const data = await response.json();
            setVersionInfo(data);
        } catch (error) {
            console.error("Помилка перевірки версії:", error);
        }
    };

    const refreshDashboard = async () => {
        if (refreshInFlight.current) return;
        refreshInFlight.current = true;
        setRefreshing(true);
        try {
            await Promise.all([fetchStats(), fetchVersion()]);
        } finally {
            refreshInFlight.current = false;
            setRefreshing(false);
        }
    };

    // Починаємо завантаження оновлення
    const startUpdate = async () => {
        if (isDownloading) return;
        setIsDownloading(true);
        setUpdateStatus({ status: 'checking', progress: 0, error: null, downloaded_bytes: 0, total_bytes: 0 });

        try {
            if (progressIntervalRef.current) clearInterval(progressIntervalRef.current);
            progressIntervalRef.current = setInterval(pollProgress, 400);
            const response = await fetch(`${API_URL}/system/update/download`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ auto_install: true }),
            });
            const data = await response.json();
            if (!data.ok) {
                clearInterval(progressIntervalRef.current);
                setUpdateStatus({ status: 'error', progress: 0, error: data.error });
                setIsDownloading(false);
                return;
            }
        } catch (error) {
            if (updateStatusRef.current?.status !== 'installing') {
                setUpdateStatus({ status: 'error', progress: 0, error: String(error) });
                setIsDownloading(false);
                clearInterval(progressIntervalRef.current);
            }
        }
    };

    // Опитуємо прогрес завантаження
    const pollProgress = async () => {
        try {
            const response = await fetch(`${API_URL}/system/update/progress`);
            const data = await response.json();
            setUpdateStatus(data);

            if (data.status === 'done' || data.status === 'installing' || data.status === 'error') {
                clearInterval(progressIntervalRef.current);
                setIsDownloading(false);
            }
        } catch (error) {
            if (updateStatusRef.current?.status !== 'installing') {
                clearInterval(progressIntervalRef.current);
                setIsDownloading(false);
            }
        }
    };

    // Запускаємо встановлювач
    const launchInstaller = async () => {
        try {
            setUpdateStatus(prev => ({ ...(prev || {}), status: 'installing', progress: 100 }));
            await fetch(`${API_URL}/system/update/launch`, { method: 'POST' });
        } catch (_) {
            // З'єднання розірветься — це нормально, бо сервер закрився
        }
    };

    useEffect(() => {
        fetchStats();
        fetchVersion();
        const refreshIfVisible = () => {
            if (!document.hidden) {
                fetchStats();
                setClockTick(Date.now());
            }
        };
        const interval = setInterval(refreshIfVisible, 30000);
        const onVisibilityChange = () => {
            if (!document.hidden) refreshIfVisible();
        };
        window.addEventListener('startup-sync-complete', fetchStats);
        document.addEventListener('visibilitychange', onVisibilityChange);
        return () => {
            window.removeEventListener('startup-sync-complete', fetchStats);
            document.removeEventListener('visibilitychange', onVisibilityChange);
            clearInterval(interval);
            if (progressIntervalRef.current) clearInterval(progressIntervalRef.current);
        };
    }, []);

    // Копіювання тексту в буфер обміну з надійним fallback для WebView2
    const copyTextToClipboard = async (text) => {
        if (!text) return false;
        try {
            if (navigator.clipboard?.writeText) {
                await navigator.clipboard.writeText(text);
                return true;
            }
        } catch (_) {
            // Використаємо резервний спосіб нижче
        }
        try {
            const area = document.createElement('textarea');
            area.value = text;
            area.style.position = 'fixed';
            area.style.opacity = '0';
            document.body.appendChild(area);
            area.select();
            const ok = document.execCommand('copy');
            document.body.removeChild(area);
            return ok;
        } catch (_) {
            return false;
        }
    };

    // Оперативна перевірка, хто з учнів зараз відсутній на поточному уроці в Logika
    const checkLiveAbsents = async (lesson) => {
        if (!lesson?.lesson_id || liveAbsentLoadingId !== null) return;
        setLiveAbsentLoadingId(lesson.lesson_id);
        try {
            const params = lesson.lesson_run_date
                ? `?lesson_date=${encodeURIComponent(lesson.lesson_run_date)}`
                : '';
            const response = await fetch(`${API_URL}/logika/live-absents/${lesson.lesson_id}${params}`, {
                method: 'POST',
            });
            const data = await response.json().catch(() => ({}));
            if (!response.ok) {
                throw new Error(data.detail || 'Не вдалося перевірити відсутніх у Logika');
            }
            setLiveAbsentData(data);
            setLiveAbsentText(data.message || '');
            if (data.all_present) {
                showToast({
                    type: 'success',
                    text: `Усі учні присутні на уроці (${data.present_count}/${data.total_count})`,
                });
            } else if (data.message) {
                const copied = await copyTextToClipboard(data.message);
                showToast({
                    type: 'success',
                    text: copied
                        ? `Скопійовано (${data.absent_count} відсутніх) — можна вставляти менеджеру`
                        : `Знайдено відсутніх: ${data.absent_count}`,
                });
            }
        } catch (error) {
            showToast({ type: 'error', text: error.message || 'Помилка перевірки відвідуваності Logika' });
        } finally {
            setLiveAbsentLoadingId(null);
        }
    };

    // Збереження додаткових учнів на відпрацювання прямо з картки сьогоднішнього уроку
    const saveTodayLessonMakeup = async (lesson, nextValue) => {
        setSavingMakeup(true);
        try {
            const response = await fetch(`${API_URL}/parents-report/schedule/${lesson.lesson_id}/extra-makeup`, {
                method: 'PATCH',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    extra_makeup_students: nextValue || '',
                    lesson_date: lesson.lesson_run_date || undefined,
                }),
            });
            const data = await response.json().catch(() => ({}));
            if (!response.ok) {
                throw new Error(data.detail || 'Не вдалося зберегти учнів на відпрацювання');
            }
            showToast({
                type: 'success',
                text: data.extra_makeup_students
                    ? `На відпрацювання додано: ${data.extra_makeup_students}`
                    : 'Список учнів на відпрацювання очищено',
            });
            setEditingMakeupLessonId(null);
            setMakeupInputValue('');
            await fetchStats();
        } catch (error) {
            showToast({ type: 'error', text: error.message || 'Помилка збереження' });
        } finally {
            setSavingMakeup(false);
        }
    };

    const formatLiveCountdown = (targetIso) => {
        const targetMs = new Date(targetIso).getTime();
        if (Number.isNaN(targetMs)) return '';
        const diffSec = Math.floor((targetMs - clockTick) / 1000);
        if (diffSec <= 0) return 'зараз';
        const totalMin = Math.max(1, Math.ceil(diffSec / 60));
        const hours = Math.floor(totalMin / 60);
        const mins = totalMin % 60;
        if (hours === 0) return `через ${mins} хв`;
        if (mins === 0) return `через ${hours} год`;
        return `через ${hours} год ${mins} хв`;
    };

    const formatDate = (isoString) => {
        const date = new Date(isoString);
        return date.toLocaleString('uk-UA', {
            day: '2-digit', month: '2-digit',
            hour: '2-digit', minute: '2-digit'
        });
    };

    const openSettingsFocus = (focus) => {
        navigate(`/settings?focus=${focus}`);
    };

    const openInfo = () => {
        navigate('/info');
    };

    const handleActionCardKeyDown = (event, focus) => {
        if (event.key === 'Enter' || event.key === ' ') {
            event.preventDefault();
            openSettingsFocus(focus);
        }
    };

    const handleInfoCardKeyDown = (event) => {
        if (event.key === 'Enter' || event.key === ' ') {
            event.preventDefault();
            openInfo();
        }
    };

    const progress = Math.max(0, Math.min(100, Number(updateStatus?.progress || 0)));
    const totalBytes = updateStatus?.total_bytes || 0;
    const downloadedBytes = updateStatus?.downloaded_bytes || 0;
    const progressIsKnown = totalBytes > 0;
    const updateRequiresManualInstall = updateStatus?.requires_manual_install ?? versionInfo?.requires_manual_install;
    const progressLabel = updateStatus?.status === 'installing'
        ? '100%'
        : progressIsKnown
            ? `${progress}%`
            : '';
    const updateStatusText = updateStatus?.status === 'checking'
        ? 'Перевіряємо оновлення...'
        : updateStatus?.status === 'installing'
            ? updateRequiresManualInstall ? 'Відкриваємо файл оновлення...' : 'Встановлюємо оновлення...'
            : 'Завантаження...';
    const updateButtonText = updateRequiresManualInstall
        ? '⬇️ Завантажити та відкрити'
        : '⬇️ Завантажити та встановити';
    const installButtonText = updateRequiresManualInstall
        ? '✅ Відкрити оновлення'
        : '✅ Встановити оновлення';

    const activeBroadcast = selectedBroadcast
        ? (stats?.upcoming_messages?.find((msg) => msg.id === selectedBroadcast.id) || selectedBroadcast)
        : null;

    if (loading && !stats) {
        return (
            <div className="page">
                <div className="loader"><div className="spinner"></div></div>
            </div>
        );
    }

    return (
        <div className="page dashboard-page">
            {versionInfo?.just_updated && (
                <div className="update-success-banner" style={{ marginBottom: 0, padding: '10px 14px' }}>
                    <strong>✅ Програму оновлено</strong>
                    <span>Встановлена версія v{versionInfo.updated_version || versionInfo.current_version}.</span>
                </div>
            )}

            {/* ===== Банер оновлення ===== */}
            {versionInfo?.update_available && (
                <div style={{
                    background: 'linear-gradient(135deg, rgba(99,102,241,0.25) 0%, rgba(139,92,246,0.25) 100%)',
                    border: '1px solid rgba(99,102,241,0.5)',
                    borderRadius: '12px',
                    padding: '10px 16px',
                    display: 'flex',
                    alignItems: 'center',
                    gap: '14px',
                    flexWrap: 'wrap',
                    flexShrink: 0,
                }}>
                    <div style={{ fontSize: '1.5rem' }}>🎉</div>
                    <div style={{ flex: 1, minWidth: '200px' }}>
                        <div style={{ fontWeight: 700, fontSize: '1rem', marginBottom: '2px' }}>
                            Доступна нова версія!
                        </div>
                    </div>

                    {/* Прогрес завантаження */}
                    {isDownloading || updateStatus?.status === 'checking' || updateStatus?.status === 'downloading' || updateStatus?.status === 'installing' ? (
                        <div style={{ minWidth: '200px', flex: 1 }}>
                            <div style={{ display: 'flex', justifyContent: 'space-between', marginBottom: '6px', fontSize: '0.85rem' }}>
                                <span>{updateStatusText}</span>
                                {progressLabel && <span>{progressLabel}</span>}
                            </div>
                            <div style={{ height: '8px', background: 'var(--bg-input)', borderRadius: '4px', overflow: 'hidden' }}>
                                <div
                                    className={!progressIsKnown && ['checking', 'downloading'].includes(updateStatus?.status) ? 'update-progress-fill unknown' : 'update-progress-fill'}
                                    style={{ width: `${updateStatus?.status === 'installing' ? 100 : progress}%` }}
                                />
                            </div>
                            {progressIsKnown && updateStatus?.status === 'downloading' && downloadedBytes > 0 && (
                                <div style={{ marginTop: '5px', color: 'var(--text-secondary)', fontSize: '0.75rem' }}>
                                    Завантажено {progress}%
                                </div>
                            )}
                            {updateStatus?.status === 'installing' && (
                                <div style={{ marginTop: '5px', color: 'var(--text-secondary)', fontSize: '0.75rem' }}>
                                    {updateRequiresManualInstall
                                        ? 'Відкриється DMG-файл. Перетягніть SchoolManager.app у Applications.'
                                        : 'Зараз відкриється вікно встановлення оновлення. Після завершення програма запуститься автоматично.'}
                                </div>
                            )}
                        </div>
                    ) : updateStatus?.status === 'done' ? (
                        <button className="btn btn-primary" onClick={launchInstaller}>
                            {installButtonText}
                        </button>
                    ) : updateStatus?.status === 'error' ? (
                        <div style={{ color: 'var(--danger)', fontSize: '0.9rem' }}>
                            ❌ Помилка: {updateStatus.error}
                        </div>
                    ) : (
                        <button className="btn btn-primary" onClick={startUpdate}>
                            {updateButtonText}
                        </button>
                    )}
                </div>
            )}

            {/* ===== Компактна шапка ===== */}
            <div className="dashboard-header">
                <h2>Головна панель</h2>
                <RefreshButton onClick={refreshDashboard} busy={refreshing} />
            </div>

            {/* ===== Картки статистики (вузька компактна смуга в 1 ряд) ===== */}
            <div className="dashboard-stats-grid">

                <IntegrationStatusCard
                    service="telegram"
                    connected={stats?.is_connected}
                    onClick={() => openSettingsFocus('telegram')}
                />
                <IntegrationStatusCard
                    service="logika"
                    connected={stats?.logika_connected}
                    standby={stats?.logika_standby}
                    name={stats?.logika_teacher_name}
                    onClick={() => openSettingsFocus('logika')}
                />

                {/* Заплановано на сьогодні */}
                <div
                    className="card dashboard-action-card dashboard-stat-card"
                    role="button"
                    tabIndex={0}
                    onClick={() => navigate('/auto-messages')}
                    style={{ borderLeftColor: 'var(--primary)' }}
                >
                    <div className="dashboard-stat-icon" style={{ background: 'rgba(99,102,241,0.1)', color: 'var(--primary)' }}>
                        <svg xmlns="http://www.w3.org/2000/svg" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                            <circle cx="12" cy="12" r="10"></circle>
                            <polyline points="12 6 12 12 16 14"></polyline>
                        </svg>
                    </div>
                    <div className="dashboard-stat-body">
                        <p className="dashboard-stat-label">Заплановано сьогодні</p>
                        <div className="dashboard-stat-value-row">
                            <h3 className="dashboard-stat-value">{stats?.today_scheduled_count || 0}</h3>
                        </div>
                    </div>
                </div>

                {/* Всього груп */}
                <div
                    className="card dashboard-action-card dashboard-stat-card"
                    role="button"
                    tabIndex={0}
                    onClick={() => openSettingsFocus('groups')}
                    onKeyDown={(event) => handleActionCardKeyDown(event, 'groups')}
                    style={{ borderLeftColor: 'var(--secondary)' }}
                >
                    <div className="dashboard-stat-icon" style={{ background: 'rgba(14,165,233,0.1)', color: 'var(--secondary)' }}>
                        <svg xmlns="http://www.w3.org/2000/svg" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                            <path d="M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2"></path>
                            <circle cx="9" cy="7" r="4"></circle>
                            <path d="M23 21v-2a4 4 0 0 0-3-3.87"></path>
                            <path d="M16 3.13a4 4 0 0 1 0 7.75"></path>
                        </svg>
                    </div>
                    <div className="dashboard-stat-body">
                        <p className="dashboard-stat-label">Всього груп</p>
                        <div className="dashboard-stat-value-row">
                            <h3 className="dashboard-stat-value">{stats?.total_groups || 0}</h3>
                        </div>
                    </div>
                </div>

                {/* Версія програми */}
                <div
                    className="card dashboard-action-card dashboard-stat-card"
                    role="button"
                    tabIndex={0}
                    onClick={openInfo}
                    onKeyDown={handleInfoCardKeyDown}
                    style={{ borderLeftColor: 'var(--accent)' }}
                >
                    <div className="dashboard-stat-icon" style={{ background: 'rgba(245,158,11,0.1)', color: 'var(--accent)' }}>
                        <svg xmlns="http://www.w3.org/2000/svg" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                            <circle cx="12" cy="12" r="10"></circle>
                            <line x1="12" y1="8" x2="12" y2="12"></line>
                            <line x1="12" y1="16" x2="12.01" y2="16"></line>
                        </svg>
                    </div>
                    <div className="dashboard-stat-body">
                        <p className="dashboard-stat-label">Версія програми</p>
                        <div className="dashboard-stat-value-row">
                            <h3 className="dashboard-stat-value">v{versionInfo?.current_version || '...'}</h3>
                            {versionInfo?.update_available ? (
                                <span className="dashboard-version-pill update">→ v{versionInfo.latest_version}</span>
                            ) : versionInfo?.update_available === false && versionInfo?.check_enabled ? (
                                <span className="dashboard-version-pill actual">✓ Актуальна</span>
                            ) : null}
                        </div>
                    </div>
                </div>
            </div>

            {/* ===== Блок «Уроки сьогодні» (розклад Logika + таймер до наступного + швидкі дії) ===== */}
            {(() => {
                const todayLessons = stats?.today_lessons || [];
                const activeLesson = todayLessons.find(l => l.status === 'in_progress');
                const nextLesson = todayLessons.find(l => l.status === 'upcoming');
                return (
                    <div className="card dashboard-today-card">
                        <div className="dashboard-today-header">
                            <div className="dashboard-today-title-group">
                                <h3 className="card-title" style={{ margin: 0 }}>📅 Уроки сьогодні</h3>
                                {todayLessons.length > 0 && (
                                    <span className="dashboard-today-count">{todayLessons.length}</span>
                                )}
                                {activeLesson ? (
                                    <>
                                        <span className="dashboard-today-live-pill live">
                                            <span className="broadcast-pill-dot" aria-hidden="true" />
                                            Зараз триває: {activeLesson.group_name} (до {activeLesson.end_time})
                                        </span>
                                        {activeLesson.has_logika && (
                                            <button
                                                type="button"
                                                className="btn btn-sm dashboard-live-absents-btn"
                                                onClick={() => checkLiveAbsents(activeLesson)}
                                                disabled={liveAbsentLoadingId !== null}
                                                title="Перевірити в Logika, хто ще не зайшов на поточний урок, і скопіювати повідомлення менеджеру"
                                            >
                                                {liveAbsentLoadingId === activeLesson.lesson_id ? 'Перевіряю…' : '👥 Хто відсутній'}
                                            </button>
                                        )}
                                    </>
                                ) : nextLesson ? (
                                    <span className="dashboard-today-live-pill next">
                                        Наступний {formatLiveCountdown(nextLesson.start_at)} · о {nextLesson.start_time}
                                    </span>
                                ) : todayLessons.length > 0 ? (
                                    <span className="dashboard-today-live-pill done">
                                        Усі сьогоднішні уроки завершено
                                    </span>
                                ) : null}
                            </div>
                            <Link to="/parents-report?tab=schedule" className="btn btn-sm btn-secondary">
                                Весь розклад
                            </Link>
                        </div>

                        {todayLessons.length === 0 ? (
                            <div className="dashboard-today-empty">
                                На сьогодні уроків за розкладом немає.
                            </div>
                        ) : (
                            <div className="dashboard-today-list">
                                {todayLessons.map((lesson) => {
                                    const isMakeupOpen = editingMakeupLessonId === lesson.lesson_id;
                                    const makeupCount = lesson.extra_makeup_students
                                        ? lesson.extra_makeup_students.split(',').map(s => s.trim()).filter(Boolean).length
                                        : 0;
                                    const reportUrl = lesson.status === 'finished' && !lesson.report_sent
                                        ? `/parents-report?tab=pending&lesson_id=${lesson.lesson_id}&lesson_date=${lesson.lesson_run_date}`
                                        : `/parents-report?tab=schedule`;

                                    return (
                                        <div
                                            key={`${lesson.lesson_id}:${lesson.start_at}`}
                                            className={`dashboard-today-row status-${lesson.status}`}
                                        >
                                            <div className="dashboard-today-row-main">
                                                <div className="dashboard-today-time-col">
                                                    <span className="dashboard-today-time">{lesson.start_time} – {lesson.end_time}</span>
                                                    <span className={`dashboard-today-status ${lesson.status} ${lesson.report_sent ? 'sent' : ''}`}>
                                                        {lesson.status === 'in_progress'
                                                            ? 'Іде зараз'
                                                            : lesson.status === 'upcoming'
                                                                ? formatLiveCountdown(lesson.start_at)
                                                                : lesson.report_sent
                                                                    ? '✓ Звіт надіслано'
                                                                    : 'Очікує звіт'}
                                                    </span>
                                                </div>

                                                <div className="dashboard-today-info-col">
                                                    <div className="dashboard-today-group">
                                                        {lesson.telegram_group_id && (
                                                            <GroupAvatar
                                                                groupId={lesson.telegram_group_id}
                                                                name={lesson.telegram_group_name || lesson.group_name}
                                                                size={24}
                                                            />
                                                        )}
                                                        <strong>{lesson.group_name}</strong>
                                                        {lesson.is_postponed && (
                                                            <span className="dashboard-today-tag postponed">Перенесено</span>
                                                        )}
                                                        {lesson.is_paused && (
                                                            <span className="dashboard-today-tag paused">На паузі</span>
                                                        )}
                                                    </div>
                                                    <div className="dashboard-today-meta">
                                                        {lesson.lesson_code ? <strong>{lesson.lesson_code}</strong> : null}
                                                        {lesson.lesson_code && lesson.lesson_title ? ' · ' : ''}
                                                        {lesson.lesson_title || lesson.course || 'Без теми'}
                                                    </div>
                                                    {lesson.extra_makeup_students && !isMakeupOpen && (
                                                        <div className="dashboard-today-makeup-note">
                                                            ❗️ На відпрацювання: {lesson.extra_makeup_students}
                                                        </div>
                                                    )}
                                                </div>

                                                <div className="dashboard-today-actions">
                                                    {lesson.has_logika && (
                                                        <button
                                                            type="button"
                                                            className={`btn btn-sm ${liveAbsentData?.lesson_id === lesson.lesson_id ? 'dashboard-live-absents-btn' : 'btn-secondary'}`}
                                                            onClick={() => checkLiveAbsents(lesson)}
                                                            disabled={liveAbsentLoadingId !== null}
                                                            title="Перевірити зараз у Logika, хто відсутній на цьому уроці, і скопіювати список менеджеру"
                                                        >
                                                            {liveAbsentLoadingId === lesson.lesson_id ? 'Перевіряю…' : '👥 Відсутні'}
                                                        </button>
                                                    )}
                                                    {!lesson.report_sent && (
                                                        <button
                                                            type="button"
                                                            className={`btn btn-sm ${makeupCount > 0 ? 'parents-makeup-toggle-active' : 'btn-secondary'}`}
                                                            onClick={() => {
                                                                if (isMakeupOpen) {
                                                                    setEditingMakeupLessonId(null);
                                                                    setMakeupInputValue('');
                                                                } else {
                                                                    setEditingMakeupLessonId(lesson.lesson_id);
                                                                    setMakeupInputValue(lesson.extra_makeup_students || '');
                                                                }
                                                            }}
                                                            title="Дописати учнів, які були не весь урок і мають прийти на відпрацювання"
                                                        >
                                                            {makeupCount > 0 ? `❗️ Відпрацювання (${makeupCount})` : '+ Відпрацювання'}
                                                        </button>
                                                    )}
                                                    <Link to={reportUrl} className="btn btn-sm btn-secondary">
                                                        Звіт
                                                    </Link>
                                                    {lesson.mapping_ready && lesson.telegram_group_id && (
                                                        <Link
                                                            to={`/messages?group_id=${lesson.telegram_group_id}`}
                                                            className="btn btn-sm btn-secondary"
                                                            title={`Написати у групу «${lesson.telegram_group_name}»`}
                                                        >
                                                            Написати
                                                        </Link>
                                                    )}
                                                </div>
                                            </div>

                                            {isMakeupOpen && (
                                                <div className="dashboard-today-makeup-editor">
                                                    <input
                                                        type="text"
                                                        className="form-input"
                                                        autoFocus
                                                        value={makeupInputValue}
                                                        onChange={(event) => setMakeupInputValue(event.target.value)}
                                                        onKeyDown={(event) => {
                                                            if (event.key === 'Enter') {
                                                                event.preventDefault();
                                                                saveTodayLessonMakeup(lesson, makeupInputValue);
                                                            }
                                                            if (event.key === 'Escape') {
                                                                setEditingMakeupLessonId(null);
                                                            }
                                                        }}
                                                        placeholder="Імена через кому (напр.: Войтенко Роман, Ярина Артем)"
                                                        disabled={savingMakeup}
                                                    />
                                                    <button
                                                        type="button"
                                                        className="btn btn-primary btn-sm"
                                                        onClick={() => saveTodayLessonMakeup(lesson, makeupInputValue)}
                                                        disabled={savingMakeup}
                                                    >
                                                        {savingMakeup ? '…' : 'Зберегти'}
                                                    </button>
                                                    {lesson.extra_makeup_students && (
                                                        <button
                                                            type="button"
                                                            className="btn btn-sm broadcast-btn-ghost broadcast-btn-danger-ghost"
                                                            onClick={() => saveTodayLessonMakeup(lesson, '')}
                                                            disabled={savingMakeup}
                                                        >
                                                            Очистити
                                                        </button>
                                                    )}
                                                    <button
                                                        type="button"
                                                        className="btn btn-secondary btn-sm"
                                                        onClick={() => setEditingMakeupLessonId(null)}
                                                        disabled={savingMakeup}
                                                    >
                                                        Скасувати
                                                    </button>
                                                </div>
                                            )}

                                            {liveAbsentData?.lesson_id === lesson.lesson_id && (
                                                <div className={`dashboard-live-absents-panel ${liveAbsentData.all_present ? 'all-present' : ''}`}>
                                                    <div className="dashboard-live-absents-head">
                                                        <span className="dashboard-live-absents-summary">
                                                            {liveAbsentData.all_present
                                                                ? `✓ Усі учні присутні (${liveAbsentData.present_count} з ${liveAbsentData.total_count})`
                                                                : `Присутні: ${liveAbsentData.present_count} з ${liveAbsentData.total_count} · Відсутні: ${liveAbsentData.absent_count}`}
                                                        </span>
                                                        <div className="dashboard-live-absents-head-actions">
                                                            <button
                                                                type="button"
                                                                className="btn btn-sm btn-secondary"
                                                                onClick={() => checkLiveAbsents(lesson)}
                                                                disabled={liveAbsentLoadingId !== null}
                                                                title="Перевірити ще раз у Logika"
                                                            >
                                                                {liveAbsentLoadingId === lesson.lesson_id ? '…' : '🔄 Оновити'}
                                                            </button>
                                                            <button
                                                                type="button"
                                                                className="btn btn-sm btn-secondary"
                                                                onClick={() => {
                                                                    setLiveAbsentData(null);
                                                                    setLiveAbsentText('');
                                                                }}
                                                                title="Закрити"
                                                            >
                                                                ✕
                                                            </button>
                                                        </div>
                                                    </div>
                                                    {!liveAbsentData.all_present && (
                                                        <div className="dashboard-live-absents-body">
                                                            <input
                                                                type="text"
                                                                className="form-input"
                                                                value={liveAbsentText}
                                                                onChange={(event) => setLiveAbsentText(event.target.value)}
                                                            />
                                                            <button
                                                                type="button"
                                                                className="btn btn-primary btn-sm"
                                                                onClick={async () => {
                                                                    const ok = await copyTextToClipboard(liveAbsentText);
                                                                    showToast({
                                                                        type: ok ? 'success' : 'error',
                                                                        text: ok ? 'Повідомлення скопійовано в буфер обміну' : 'Не вдалося скопіювати текст',
                                                                    });
                                                                }}
                                                            >
                                                                📋 Скопіювати
                                                            </button>
                                                        </div>
                                                    )}
                                                </div>
                                            )}
                                        </div>
                                    );
                                })}
                            </div>
                        )}
                    </div>
                );
            })()}

            {/* ===== Дві колонки: Звіти батькам (зліва) та Найближчі розсилки (справа) ===== */}
            <div className="dashboard-bottom-grid">
                {/* ЛІВА КОЛОНКА: Статус звітів батькам */}
                <div className="card dashboard-panel-card">
                    <div className="card-header dashboard-panel-header">
                        <div style={{ display: 'flex', alignItems: 'center', gap: '8px', flexWrap: 'wrap' }}>
                            <h3 className="card-title" style={{ margin: 0 }}>📊 Звіти батькам</h3>
                            {stats?.reports_info?.auto_reports_enabled ? (
                                <span className="badge" style={{ background: 'rgba(34,197,94,0.15)', color: 'var(--success)', border: '1px solid rgba(34,197,94,0.3)', padding: '2px 8px' }}>
                                    ⚡ Автозвіти: Увімкнено
                                </span>
                            ) : (
                                <span className="badge" style={{ background: 'rgba(255,255,255,0.08)', color: 'var(--text-secondary)', padding: '2px 8px' }}>
                                    📝 Ручний режим
                                </span>
                            )}
                        </div>
                        <Link to="/parents-report" className="btn btn-sm btn-secondary">Управління звітами</Link>
                    </div>

                    <div className="dashboard-panel-body">
                    {/* Якщо увімкнені автозвіти -> показуємо картку найближчого автозвіту */}
                    {stats?.reports_info?.auto_reports_enabled && stats?.reports_info?.next_auto_report && (
                        <div style={{
                            background: 'linear-gradient(135deg, rgba(34,197,94,0.08) 0%, rgba(14,165,233,0.08) 100%)',
                            border: '1px solid rgba(34,197,94,0.25)',
                            borderRadius: '10px',
                            padding: '10px 13px',
                            marginBottom: '10px',
                        }}>
                            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '4px' }}>
                                <div style={{ fontSize: '0.78rem', fontWeight: 600, color: 'var(--success)', textTransform: 'uppercase', letterSpacing: '0.4px' }}>
                                    ⚡ Найближчий автозвіт
                                </div>
                                <span className="badge" style={{ background: 'rgba(34,197,94,0.2)', color: 'var(--success)' }}>
                                    {stats.reports_info.next_auto_report.time_left}
                                </span>
                            </div>
                            <div style={{ fontWeight: 600, fontSize: '0.92rem', color: 'var(--text-primary)', marginBottom: '2px' }}>
                                {stats.reports_info.next_auto_report.group_name}
                            </div>
                            <div style={{ fontSize: '0.8rem', color: 'var(--text-secondary)', marginBottom: '6px' }}>
                                {stats.reports_info.next_auto_report.lesson_code ? <strong>{stats.reports_info.next_auto_report.lesson_code}: </strong> : null}
                                {stats.reports_info.next_auto_report.lesson_title}
                            </div>
                            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', fontSize: '0.76rem', color: 'var(--text-secondary)', borderTop: '1px solid rgba(255,255,255,0.08)', paddingTop: '6px' }}>
                                <span>Час відправки: <strong>{formatDate(stats.reports_info.next_auto_report.report_time)}</strong></span>
                                <span>{stats.reports_info.next_auto_report.mapping_ready ? `Чат: ${stats.reports_info.next_auto_report.telegram_group_name}` : '⚠️ TG не вибрано'}</span>
                            </div>
                        </div>
                    )}

                    {/* Звіти, які потребують відправки */}
                    {stats?.reports_info?.pending_reports && stats.reports_info.pending_reports.length > 0 ? (
                        <div>
                            <div style={{ fontSize: '0.8rem', fontWeight: 600, color: 'var(--text-secondary)', marginBottom: '8px' }}>
                                {stats?.reports_info?.auto_reports_enabled
                                    ? `Попередні уроки, що очікують звіт (${stats.reports_info.pending_reports.length}):`
                                    : `Уроки, що очікують відправки в ручному режимі (${stats.reports_info.pending_reports.length}):`}
                            </div>
                            <div style={{ display: 'flex', flexDirection: 'column', gap: '6px' }}>
                                {stats.reports_info.pending_reports.map((item) => (
                                    <div
                                        key={`${item.id}:${item.lesson_run_date}`}
                                        style={{
                                            padding: '8px 11px',
                                            background: 'var(--bg-input, rgba(255,255,255,0.03))',
                                            border: '1px solid var(--border)',
                                            borderRadius: '8px',
                                            display: 'flex',
                                            justifyContent: 'space-between',
                                            alignItems: 'center',
                                            gap: '10px',
                                        }}
                                    >
                                        <div style={{ minWidth: 0, flex: 1 }}>
                                            <div style={{ fontWeight: 600, fontSize: '0.86rem', whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis' }}>
                                                {item.group_name}
                                            </div>
                                            <div style={{ fontSize: '0.76rem', color: 'var(--text-secondary)', marginTop: '1px' }}>
                                                {item.lesson_code ? <strong>{item.lesson_code} • </strong> : null}
                                                {item.start_time} • {item.lesson_date}
                                                {item.mapping_ready ? ` • ${item.telegram_group_name}` : ' • ⚠️ TG не вибрано'}
                                            </div>
                                            {item.manual_required && <div style={{ fontSize: '0.76rem', color: 'var(--warning)', marginTop: '3px' }}>
                                                Ручне рішення: {item.manual_reason}
                                            </div>}
                                        </div>
                                        <Link
                                            to={`/parents-report?tab=pending&lesson_id=${item.id}&lesson_date=${item.lesson_run_date}`}
                                            className="btn btn-secondary btn-sm"
                                            style={{ whiteSpace: 'nowrap', fontSize: '0.78rem', padding: '4px 10px' }}
                                        >
                                            Відправити →
                                        </Link>
                                    </div>
                                ))}
                            </div>
                        </div>
                    ) : (
                        <div className="empty-state dashboard-compact-empty">
                            <div style={{ fontSize: '1.7rem', marginBottom: '6px' }}>✅</div>
                            <p style={{ fontSize: '0.95rem', fontWeight: 600, margin: '0 0 3px' }}>Усі звіти відправлено</p>
                            <p style={{ fontSize: '0.8rem', color: 'var(--text-secondary)', margin: 0 }}>
                                {stats?.reports_info?.auto_reports_enabled
                                    ? 'Автозвіти увімкнені і відправлятимуться після завершення наступних уроків.'
                                    : "Нові уроки, які потребують звітів, з'являться тут після їх проведення."}
                            </p>
                        </div>
                    )}
                    </div>
                </div>

                {/* ПРАВА КОЛОНКА: Найближчі розсилки */}
                <div className="card dashboard-panel-card">
                    <div className="card-header dashboard-panel-header">
                        <h3 className="card-title" style={{ margin: 0 }}>Найближчі розсилки</h3>
                        <Link to="/auto-messages" className="btn btn-sm btn-secondary">Управління розкладом</Link>
                    </div>

                    <div className="dashboard-panel-body">
                    {stats?.upcoming_messages && stats.upcoming_messages.length > 0 ? (
                        <div className="table-container dashboard-upcoming-table-wrap">
                            <table className="table dashboard-upcoming-table">
                                <thead>
                                    <tr>
                                        <th style={{ width: '90px' }}>Коли</th>
                                        <th style={{ width: '110px' }}>Залишилось</th>
                                        <th style={{ width: '36%' }}>Група</th>
                                        <th>Повідомлення</th>
                                    </tr>
                                </thead>
                                <tbody>
                                    {stats.upcoming_messages.map(msg => (
                                        <tr
                                            key={msg.id}
                                            className="dashboard-upcoming-row"
                                            role="button"
                                            tabIndex={0}
                                            title="Натисніть, щоб переглянути або відредагувати розсилку"
                                            onClick={() => setSelectedBroadcast(msg)}
                                            onKeyDown={(event) => {
                                                if (event.key === 'Enter' || event.key === ' ') {
                                                    event.preventDefault();
                                                    setSelectedBroadcast(msg);
                                                }
                                            }}
                                        >
                                            <td style={{ fontWeight: 500, color: 'var(--primary-light)', whiteSpace: 'nowrap' }}>
                                                {formatDate(msg.target_datetime)}
                                            </td>
                                            <td>
                                                <span className="badge" style={{ background: 'rgba(255,255,255,0.1)', color: 'var(--text-secondary)', whiteSpace: 'normal', lineHeight: 1.2 }}>
                                                    {msg.time_left}
                                                </span>
                                            </td>
                                            <td style={{ fontWeight: 600, wordBreak: 'break-word' }}>
                                                <div className="group-name-with-avatar">
                                                    <GroupAvatar groupId={msg.group_id} name={msg.group_name} size={26} />
                                                    <span>{msg.group_name}</span>
                                                </div>
                                            </td>
                                            <td>
                                                <div className="dashboard-upcoming-preview">
                                                    {stripTelegramFormatting(msg.message).trim() || 'Без тексту'}
                                                </div>
                                            </td>
                                        </tr>
                                    ))}
                                </tbody>
                            </table>
                        </div>
                    ) : (
                        <div className="empty-state dashboard-compact-empty">
                            <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" style={{ width: '40px', height: '40px', marginBottom: '10px', opacity: 0.5 }}>
                                <rect x="3" y="4" width="18" height="18" rx="2" ry="2"></rect>
                                <line x1="16" y1="2" x2="16" y2="6"></line>
                                <line x1="8" y1="2" x2="8" y2="6"></line>
                                <line x1="3" y1="10" x2="21" y2="10"></line>
                            </svg>
                            <p style={{ fontSize: '0.98rem', marginBottom: '4px' }}>Немає активних розсилок</p>
                            <p style={{ fontSize: '0.82rem' }}>Заплановані повідомлення з'являться тут</p>
                        </div>
                    )}
                    </div>
                </div>
            </div>

            {activeBroadcast && (
                <UpcomingBroadcastModal
                    item={activeBroadcast}
                    onClose={() => setSelectedBroadcast(null)}
                    onChanged={fetchStats}
                />
            )}
        </div>
    );
}
