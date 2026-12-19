/* PETIT Morph Island status controller:
 * Aggregates live session, coding activity, notifications, and chat/voice state
 * into the top-center floating Morph Island.
 */
(() => {
  'use strict';
  if (window.PetitIslandStatus || !window.PetitMorphIsland) return;
  if (!document.querySelector('.universe-shell')) return;

  // Only actively running work, approval waits, and review/stop notices belong in the Island;
  // queued/proposed jobs are waiting to start and are not "開発中".
  const ACTIVE_JOB_STATUSES = new Set(['running', 'merging', 'ready_for_review', 'merged_for_review', 'waiting_approval']);
  // Jobs that stopped without a result are announced for a day, like a finished one.
  const STOPPED_JOB_STATUSES = new Set(['failed', 'checks_failed', 'interrupted']);
  const STOPPED_NOTICE_MS = 24 * 60 * 60 * 1000;
  // One-time notices: shown until the user has gone to Develop once.
  const NOTICE_JOB_STATUSES = new Set(['ready_for_review', 'merged_for_review', ...STOPPED_JOB_STATUSES]);
  const JOB_LABELS = {
    running: '開発中', merging: 'CI確認・マージ中', queued: '開発待機中', ready_for_review: '完了しました',
    merged_for_review: 'PRマージ済み（レビュー待ち）', proposed: '開発提案',
    waiting_approval: '承認待ちです', failed: '開発が失敗しました', checks_failed: 'チェック失敗',
    interrupted: '開発が中断しました',
  };
  const NOTIFICATION_NOTICE_MS = 30 * 60 * 1000;
  const POLL_MS = 20000;

  const store = {
    ephemeral: null,       // { state, label, detail, icon, timer }
    activeSession: null,   // work_sessions active object
    codingJobs: [],        // active coding jobs
    notifications: [],     // pending notification events
  };

  let island = null;
  let pollTimer = null;
  let tickTimer = null;
  let noticeTimer = null;
  let activeRead = null;
  const NOTICE_CHAIN_DELAY_MS = 7000;

  // "完了しました" is a one-time notice: once the user has gone to Develop for a job, it stays dismissed.
  const SEEN_KEY = 'petit-island-seen-reviews';
  const ANNOUNCED_KEY = 'petit-mascot-announced-v1';
  const seenReviews = new Set();
  const announcedNotices = new Set();
  const loadIdSet = (key, target) => {
    try {
      const saved = JSON.parse(window.localStorage?.getItem(key) || '[]');
      if (Array.isArray(saved)) saved.forEach((id) => target.add(String(id)));
    } catch { /* Storage can be unavailable; the notice then resets on reload. */ }
  };
  const saveIdSet = (key, target) => {
    try {
      window.localStorage?.setItem(key, JSON.stringify([...target].slice(-200)));
    } catch { /* Kept in memory for this page only. */ }
  };
  loadIdSet(SEEN_KEY, seenReviews);
  loadIdSet(ANNOUNCED_KEY, announcedNotices);

  const visibleJobs = () => store.codingJobs.filter(
    (job) => !(NOTICE_JOB_STATUSES.has(job.status) && seenReviews.has(String(job.id))),
  );

  const isRecent = (value, windowMs) => {
    const time = Date.parse(value || '');
    return Number.isFinite(time) && Date.now() - time < windowMs;
  };

  const acknowledgeReviews = (ids) => {
    const targets = Array.isArray(ids)
      ? ids
      : store.codingJobs.filter((job) => NOTICE_JOB_STATUSES.has(job.status)).map((job) => job.id);
    let changed = false;
    for (const id of targets) {
      if (id == null || seenReviews.has(String(id))) continue;
      seenReviews.add(String(id));
      changed = true;
    }
    if (!changed) return;
    saveIdSet(SEEN_KEY, seenReviews);
    syncDisplay();
  };

  const truncateNotice = (text, max = 56) => {
    const compact = String(text || '').replace(/\s+/g, ' ').trim();
    if (!compact) return '';
    return compact.length > max ? `${compact.slice(0, max - 1)}…` : compact;
  };

  const isMergeDevelopmentNotice = (item) => (
    item?.category === 'development' && /マージ/.test(String(item?.title || ''))
  );

  const notificationMascotOptions = (item) => {
    const title = String(item?.title || '');
    if (/マージしました/.test(title)) return { emotion: 'joy', action: 'celebrate' };
    if (/マージできませんでした/.test(title)) return { emotion: 'worried', action: 'shake' };
    return undefined;
  };

  const formatNotificationNotice = (item) => {
    const title = String(item?.title || '').trim();
    const message = String(item?.body || item?.message || '').trim();
    if (title && message && !message.includes(title)) return truncateNotice(`${title}: ${message}`);
    return truncateNotice(title || message || '新しい通知があるよ');
  };

  const formatJobNotice = (job) => {
    const summary = truncateNotice(job?.summary || '', 26);
    const suffix = summary ? `（${summary}）` : '';
    if (job.status === 'ready_for_review' || job.status === 'merged_for_review') {
      const prefix = job.status === 'merged_for_review' ? 'PRがマージされたよ！' : '開発が終わったよ！';
      return { text: `${prefix}${suffix}`, options: { emotion: 'joy', action: 'celebrate' } };
    }
    if (job.status === 'waiting_approval') {
      return { text: `承認待ちがあるよ！${suffix}`, options: { emotion: 'curious', action: 'nod' } };
    }
    const label = JOB_LABELS[job.status] || '開発が止まったよ';
    return { text: `${label}${suffix}`, options: { emotion: 'worried', action: 'shake' } };
  };

  const scheduleNextMascotNotice = () => {
    if (noticeTimer) return;
    noticeTimer = setTimeout(() => {
      noticeTimer = null;
      announceMascotNotices();
    }, NOTICE_CHAIN_DELAY_MS);
  };

  const announceMascotNotices = () => {
    const mascotWeb = window.PetitMascotWeb;
    if (!mascotWeb?.notify) return;

    const unseenJobs = visibleJobs().filter(
      (job) => (NOTICE_JOB_STATUSES.has(job.status) || job.status === 'waiting_approval')
        && job?.id != null
        && !announcedNotices.has(`j:${job.id}:${job.status}`),
    );
    const unseenNotifs = store.notifications.filter(
      (item) => item?.id != null && !announcedNotices.has(`n:${item.id}`),
    );
    if (!unseenJobs.length && !unseenNotifs.length) return;

    let spoken = false;
    let hasRemaining = false;
    if (unseenJobs.length) {
      const targetJob = unseenJobs.find((j) => j.status === 'waiting_approval') || unseenJobs[0];
      const { text, options } = formatJobNotice(targetJob);
      spoken = Boolean(mascotWeb.notify(text, options));
      if (spoken) {
        announcedNotices.add(`j:${targetJob.id}:${targetJob.status}`);
        hasRemaining = unseenJobs.length > 1 || unseenNotifs.length > 0;
      }
    } else {
      const latest = unseenNotifs[0];
      const baseText = formatNotificationNotice(latest);
      const extra = unseenNotifs.length > 1 ? ` ほか${unseenNotifs.length - 1}件` : '';
      const options = notificationMascotOptions(latest);
      spoken = Boolean(options ? mascotWeb.notify(`${baseText}${extra}`, options) : mascotWeb.notify(`${baseText}${extra}`));
      if (spoken) {
        for (const item of unseenNotifs) announcedNotices.add(`n:${item.id}`);
      }
    }
    if (!spoken) return;

    saveIdSet(ANNOUNCED_KEY, announcedNotices);
    if (hasRemaining) scheduleNextMascotNotice();
  };

  const formatElapsed = (session) => {
    if (!session?.started_at) return '00:00';
    const start = Date.parse(session.started_at);
    if (!Number.isFinite(start)) return '00:00';
    let end = Date.now();
    if (session.status === 'paused' && session.paused_at) {
      const pausedAt = Date.parse(session.paused_at);
      if (Number.isFinite(pausedAt)) end = pausedAt;
    }
    const pausedMs = Number(session.paused_total_seconds || 0) * 1000;
    const sec = Math.max(0, Math.floor((end - start - pausedMs) / 1000));
    const h = Math.floor(sec / 3600);
    const m = Math.floor((sec % 3600) / 60);
    const s = sec % 60;
    const mm = String(m).padStart(2, '0');
    const ss = String(s).padStart(2, '0');
    return h > 0 ? `${h}:${mm}:${ss}` : `${mm}:${ss}`;
  };

  const navigateTo = (view) => {
    if (window.PetitAppShell?.activateView) {
      window.PetitAppShell.activateView(view);
      return;
    }
    const tab = document.querySelector(`.view-tab[data-view="${view}"]`);
    if (tab instanceof HTMLElement) tab.click();
  };

  const computeView = () => {
    if (store.ephemeral) {
      return store.ephemeral;
    }

    const jobs = visibleJobs();
    // A job waiting for the user's decision comes first; then running work; then results.
    const runningJob = jobs.find((j) => j.status === 'waiting_approval')
      || jobs.find((j) => j.status === 'running')
      || jobs[0];
    if (runningJob) {
      const statusText = JOB_LABELS[runningJob.status] || '開発提案';
      const detail = runningJob.summary
        ? String(runningJob.summary).slice(0, 28)
        : NOTICE_JOB_STATUSES.has(runningJob.status) || runningJob.status === 'waiting_approval'
          ? 'タップして確認'
          : 'Developで確認できます';
      const sessionTrailing = store.activeSession?.status === 'active'
        ? formatElapsed(store.activeSession)
        : '';
      return {
        state: 'develop',
        label: statusText,
        detail,
        trailing: sessionTrailing,
        badge: '',
        view: 'development',
        jobId: runningJob.id,
      };
    }

    if (store.notifications.length > 0) {
      const latest = store.notifications[0];
      const title = latest?.title || latest?.message || '新しい通知があります';
      return {
        state: 'notification',
        label: String(title).slice(0, 24),
        detail: 'タップして通知を確認',
        badge: `${store.notifications.length}件`,
        view: 'reminders',
      };
    }

    if (store.activeSession && ['active', 'paused'].includes(store.activeSession.status)) {
      const taskName = store.activeSession.task_title || store.activeSession.task || store.activeSession.title || '作業中';
      const paused = store.activeSession.status === 'paused';
      return {
        state: 'session',
        label: paused ? `一時停止: ${taskName}` : taskName,
        detail: '',
        trailing: paused ? '停止中' : formatElapsed(store.activeSession),
        view: 'focus',
      };
    }

    return {
      state: 'idle',
      label: 'PETIT',
      detail: '',
      trailing: '',
      badge: '',
      view: null,
    };
  };

  function syncDisplay() {
    if (!island) return;
    const next = computeView();
    island.setState(next.state, {
      label: next.label,
      detail: next.detail || '',
      trailing: next.trailing || '',
      badge: next.badge || '',
      icon: next.icon,
    });
  }

  const safeFetchJson = async (url, signal) => {
    try {
      const res = await fetch(url, { credentials: 'same-origin', cache: 'no-store', signal });
      if (!res.ok) return null;
      return await res.json();
    } catch {
      return null;
    }
  };

  const refresh = async () => {
    if (activeRead || document.hidden) return;
    const request = new AbortController();
    activeRead = request;
    const timeout = setTimeout(() => request.abort(), 6000);
    try {
      const [sessionData, codingData, notifData] = await Promise.all([
        safeFetchJson('/api/work-sessions/active', request.signal),
        safeFetchJson('/api/coding/activity?limit=10', request.signal),
        safeFetchJson('/api/notifications/events?state=unread&limit=10', request.signal),
      ]);
      if (sessionData && 'session' in sessionData) {
        store.activeSession = sessionData.session || null;
      }
      if (codingData && Array.isArray(codingData.jobs)) {
        store.codingJobs = codingData.jobs.filter((j) => ACTIVE_JOB_STATUSES.has(j.status)
          || (STOPPED_JOB_STATUSES.has(j.status) && isRecent(j.updated_at, STOPPED_NOTICE_MS)));
      }
      if (notifData && Array.isArray(notifData.events)) {
        // Fresh unread notices only; older ones stay in the notification centre. Develop jobs show as jobs above,
        // except CI-merge outcome notices which have no dedicated codingJobs notice state.
        store.notifications = notifData.events.filter(
          (item) => (item.category !== 'development' || isMergeDevelopmentNotice(item))
            && isRecent(item.created_at, NOTIFICATION_NOTICE_MS),
        );
      }
      syncDisplay();
      announceMascotNotices();
    } finally {
      clearTimeout(timeout);
      activeRead = null;
    }
  };

  const setEphemeral = (next, autoClearMs = 0) => {
    if (store.ephemeral?.timer) clearTimeout(store.ephemeral.timer);
    if (!next) {
      store.ephemeral = null;
      syncDisplay();
      return;
    }
    const timer = autoClearMs > 0 ? setTimeout(() => {
      store.ephemeral = null;
      syncDisplay();
    }, autoClearMs) : null;
    store.ephemeral = { ...next, timer };
    syncDisplay();
  };

  const onMascotSignal = (event) => {
    const s = event.detail?.state;
    if (s === 'thinking') {
      setEphemeral({ state: 'working', label: '考えています…', detail: '', icon: 'dot', view: 'chat' });
    } else if (s === 'listening') {
      setEphemeral({ state: 'listening', label: '聞いています…', detail: '', icon: 'mic', view: 'chat' });
    } else if (s === 'speaking') {
      setEphemeral({ state: 'listening', label: '話しています…', detail: '', icon: 'mic', view: 'chat' });
    } else if (s === 'approval') {
      setEphemeral({ state: 'notification', label: '承認待ちがあります', detail: 'チャットで確認してください', icon: 'bell', view: 'chat' }, 6000);
    } else if (s === 'error') {
      setEphemeral({ state: 'error', label: '確認が必要です', detail: '', icon: 'alert', view: 'chat' }, 3500);
    } else if (s === 'success') {
      setEphemeral({ state: 'success', label: '完了しました', detail: '', icon: 'check', view: 'chat' }, 2500);
    } else if (s === 'idle' || s === 'happy' || s === 'sleeping') {
      setEphemeral(null);
    }
  };

  const onVisibilityChange = () => {
    if (document.hidden) activeRead?.abort();
    else void refresh();
  };

  const onAreaChange = (event) => {
    if (event.detail?.area === 'development') acknowledgeReviews();
  };

  const mountIsland = () => {
    const dock = document.createElement('div');
    dock.className = 'petit-island-dock';
    document.body.appendChild(dock);

    island = window.PetitMorphIsland.mount(dock, {
      initialState: 'idle',
      onClick: () => {
        const current = computeView();
        if (current.view) {
          navigateTo(current.view);
          if (current.view === 'development') {
            acknowledgeReviews();
            void window.PetitDevelopment?.openJobThread?.(current.jobId);
          }
        } else {
          void refresh();
        }
      },
    });

    document.addEventListener('petit:mascot', onMascotSignal);
    document.addEventListener('petit:working-task', () => { void refresh(); });
    window.addEventListener('petit:area-change', onAreaChange);
    window.addEventListener('petit:mascot-web-ready', announceMascotNotices);
    document.addEventListener('visibilitychange', onVisibilityChange);

    tickTimer = setInterval(() => {
      if (!store.ephemeral && store.activeSession?.status === 'active') {
        syncDisplay();
      }
    }, 1000);

    pollTimer = setInterval(() => { void refresh(); }, POLL_MS);
    void refresh();
  };

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', mountIsland, { once: true });
  } else {
    mountIsland();
  }

  window.PetitIslandStatus = Object.freeze({
    refresh,
    acknowledgeReviews,
    setState: (state, overrides) => island?.setState(state, overrides),
    destroy() {
      activeRead?.abort();
      document.removeEventListener('visibilitychange', onVisibilityChange);
      if (pollTimer) clearInterval(pollTimer);
      if (tickTimer) clearInterval(tickTimer);
      if (noticeTimer) clearTimeout(noticeTimer);
      noticeTimer = null;
      document.removeEventListener('petit:mascot', onMascotSignal);
      window.removeEventListener('petit:area-change', onAreaChange);
      window.removeEventListener('petit:mascot-web-ready', announceMascotNotices);
      island?.destroy();
    },
  });
})();
