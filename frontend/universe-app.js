// PETIT Universe — Life > Project > Task UI with server-backed work sessions.
(() => {
  const randomId = () => (
    globalThis.crypto?.randomUUID
      ? globalThis.crypto.randomUUID()
      : `petit-${Date.now()}-${Math.random().toString(36).slice(2)}`
  );

  const STORAGE = {
    selectedProject: "petit_universe_selected_project",
    activeTask: "petit_universe_active_task_id",
    workSession: "petit_universe_work_session_id",
  };

  // Remove the old client-only timer. Selection must never count as work time.
  localStorage.removeItem("petit_universe_active_started_at");

  const state = {
    briefing: null,
    tasks: [],
    selectedProject: localStorage.getItem(STORAGE.selectedProject) || "",
    selectedTaskId: null,
    overviewSelectionId: null,
    activeTaskId: localStorage.getItem(STORAGE.activeTask),
    workSessionId: localStorage.getItem(STORAGE.workSession),
    workSession: null,
    filter: "high",
    sessionId: window.PETIT_SESSION?.id || localStorage.getItem("petit_session_id") || randomId(),
    history: [],
    busyTaskIds: new Set(),
    workSessionBusy: false,
    autoStopReported: false,
  };
  const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
  let orbitFrame = null;
  let orbitClock = 0;
  let orbitLastFrame = 0;
  if (state.sessionId) localStorage.setItem("petit_session_id", state.sessionId);

  const byId = (id) => document.getElementById(id);
  const panels = Array.from(document.querySelectorAll("[data-view-panel]"));
  const tabs = Array.from(document.querySelectorAll("[data-view]"));
  const filters = Array.from(document.querySelectorAll("[data-filter]"));
  const nodesEl = byId("task-nodes");
  const objectiveNodeEl = byId("objective-node");
  const detailPanelEl = byId("detail-panel");
  const detailTemplate = byId("detail-template");
  const taskTableBodyEl = byId("task-table-body");
  const constellationGridEl = byId("constellation-grid");
  const universeSummaryEl = byId("universe-summary");
  const focusTitleEl = byId("focus-title");
  const focusProjectNameEl = byId("focus-project-name");
  const focusProjectSelectEl = byId("focus-project-select");
  const focusEmptyEl = byId("focus-empty");
  const activeLabelEl = byId("active-task-label");
  const activeElapsedEl = byId("active-elapsed");
  const workSessionStateEl = byId("work-session-state");
  const workContinueEl = byId("work-session-continue");
  const workPauseEl = byId("work-session-pause");
  const workEndEl = byId("work-session-end");
  const syncPillEl = byId("sync-pill");
  const messagesEl = byId("messages");
  const chatFormEl = byId("chat-form");
  const chatInputEl = byId("chat-input");
  const chatStatusEl = byId("chat-status");
  const feedbackEl = byId("task-feedback");
  const feedbackCopyEl = feedbackEl?.querySelector("[data-feedback-copy]");
  const feedbackActionEl = feedbackEl?.querySelector("[data-feedback-action]");
  let feedbackTimer = null;
  let lastWorkSessionPollAt = 0;

  const normalizeStatus = (value) => String(value || "Ready").trim();
  const isDone = (task) => ["done", "canceled", "cancelled", "chancel", "完了"].includes(normalizeStatus(task.status).toLowerCase());
  const priorityOf = (task) => String(task.priority || "").trim().toLowerCase();
  const isHigh = (task) => priorityOf(task) === "high";
  const isLow = (task) => priorityOf(task) === "low";
  const isMid = (task) => ["mid", "medium"].includes(priorityOf(task));
  const isRootTask = (task) => task?.hierarchy_role === "root" || !task?.parent_task_id;

  const dueStateOf = (task) => {
    const due = String(task?.due_date || "").slice(0, 10);
    if (!due) return "";
    const today = new Date().toLocaleDateString("sv-SE", { timeZone: "Asia/Tokyo" });
    const gap = (Date.parse(`${due}T00:00:00+09:00`) - Date.parse(`${today}T00:00:00+09:00`)) / 86400000;
    if (gap < 0) return "overdue";
    if (gap <= 3) return "near-3";
    if (gap <= 7) return "near-7";
    return "far";
  };
  const taskKey = (task, index = 0) => String(task.id || task.external_id || task.url || `task-${index}`);
  const taskProject = (task) => String(task.project_title || task.project_name || "未分類").trim() || "未分類";
  const taskNumericId = (task) => /^\d+$/.test(String(task.id || "")) ? Number(task.id) : null;
  const animateTaskExit = async (task) => {
    if (!task) return false;
    const key = taskKey(task, state.tasks.indexOf(task));
    return window.PetitUnivWebGL?.animateTaskExit?.(key) || false;
  };
  const text = (value, fallback = "—") => {
    const normalized = String(value ?? "").trim();
    return normalized || fallback;
  };
  const highTasks = () => state.tasks.filter((task) => isHigh(task) && !isDone(task));
  const lowTasks = () => state.tasks.filter((task) => isLow(task) && !isDone(task));
  const openTasks = () => state.tasks.filter((task) => !isDone(task));

  const switchView = (name) => {
    tabs.forEach((tab) => {
      const active = tab.dataset.view === name;
      tab.classList.toggle("is-active", active);
      tab.setAttribute("aria-selected", String(active));
    });
    panels.forEach((panel) => {
      const active = panel.dataset.viewPanel === name;
      panel.hidden = !active;
      panel.classList.toggle("is-active", active);
      panel.classList.remove("is-entering");
      if (active && panel.dataset.motionSeen !== "true" && !reducedMotion.matches) {
        panel.dataset.motionSeen = "true";
        panel.classList.add("is-entering");
        panel.addEventListener("animationend", () => panel.classList.remove("is-entering"), { once: true });
      }
    });
    if (!["universe", "tasks"].includes(name)) state.overviewSelectionId = null;
    if (name === "chat") chatInputEl?.focus();
    renderCurrentDetail();
  };

  tabs.forEach((tab) => tab.addEventListener("click", () => switchView(tab.dataset.view)));

  const syncClass = (task) => {
    const value = String(task.sync_status || "synced").toLowerCase();
    return ["pending", "synced", "failed", "conflict"].includes(value) ? value : "synced";
  };

  const aggregateSync = () => {
    const values = state.tasks.map(syncClass);
    if (values.includes("conflict")) return ["同期競合あり", "error"];
    if (values.includes("failed")) return ["同期失敗あり", "error"];
    if (values.includes("pending")) return ["Notionへ同期中", "warning"];
    return ["同期済み", "synced"];
  };

  const areaLabel = (value) => ({
    personal: "Personal",
    group: "Group",
    university: "University",
    work: "Work",
  }[value] || "Unsorted");

  const priorityRank = (task) => {
    if (isHigh(task)) return 0;
    if (isMid(task)) return 1;
    if (isLow(task)) return 2;
    return 3;
  };

  const sortedTasks = (tasks) => [...tasks].sort((left, right) => {
    const priority = priorityRank(left) - priorityRank(right);
    if (priority) return priority;
    const leftDue = String(left.due_date || "9999-12-31");
    const rightDue = String(right.due_date || "9999-12-31");
    return leftDue.localeCompare(rightDue, "ja");
  });

  const projectGroups = () => {
    const grouped = new Map();
    openTasks().forEach((task) => {
      const project = taskProject(task);
      const current = grouped.get(project) || { project, tasks: [], area: task.area };
      current.tasks.push(task);
      if (!current.area && task.area) current.area = task.area;
      grouped.set(project, current);
    });
    return Array.from(grouped.values())
      .map((group) => ({ ...group, tasks: sortedTasks(group.tasks) }))
      .sort((left, right) => {
        const highDifference = right.tasks.filter(isHigh).length - left.tasks.filter(isHigh).length;
        if (highDifference) return highDifference;
        return left.project.localeCompare(right.project, "ja");
      });
  };

  const projectNames = () => projectGroups().map((group) => group.project);
  const projectTasks = (project = state.selectedProject) => openTasks().filter((task) => taskProject(task) === project);
  const focusTasks = () => sortedTasks(projectTasks().filter((task) => !isRootTask(task)));

  const activeTask = () => state.tasks.find((task, index) => taskKey(task, index) === state.activeTaskId) || null;
  const workingTaskId = () => {
    const session = state.workSession;
    if (!session?.task_id || ["paused", "ended", "auto_stopped"].includes(session.status)) return null;
    const index = state.tasks.findIndex((task, index) => taskKey(task, index) === String(session.task_id) || String(task.external_id || "") === String(session.task_id));
    return index >= 0 ? taskKey(state.tasks[index], index) : null;
  };
  const selectedTask = () => state.tasks.find((task, index) => taskKey(task, index) === state.selectedTaskId) || null;

  const ensureSelectedProject = () => {
    const names = projectNames();
    if (!names.length) {
      state.selectedProject = "";
      localStorage.removeItem(STORAGE.selectedProject);
      return;
    }
    if (!names.includes(state.selectedProject)) {
      const active = activeTask();
      if (active && names.includes(taskProject(active))) {
        state.selectedProject = taskProject(active);
      } else {
        const firstWithHigh = projectGroups().find((group) => group.tasks.some(isHigh));
        state.selectedProject = firstWithHigh?.project || names[0];
      }
    }
    localStorage.setItem(STORAGE.selectedProject, state.selectedProject);
  };

  const selectProject = (project, { openFocus = true } = {}) => {
    if (!projectNames().includes(project)) return;
    state.selectedProject = project;
    localStorage.setItem(STORAGE.selectedProject, project);
    const current = selectedTask();
    if (current && taskProject(current) !== project) state.selectedTaskId = null;
    const first = focusTasks()[0] || projectTasks()[0] || null;
    if (!state.selectedTaskId && first) state.selectedTaskId = taskKey(first, state.tasks.indexOf(first));
    renderAll();
    if (openFocus) switchView("focus");
  };

  const moveProject = (direction) => {
    const names = projectNames();
    if (!names.length) return;
    const currentIndex = Math.max(0, names.indexOf(state.selectedProject));
    const nextIndex = (currentIndex + direction + names.length) % names.length;
    selectProject(names[nextIndex]);
  };

  const orbitPosition = (index, total, elapsedSeconds = 0) => {
    const capacity = 8;
    const ringIndex = Math.floor(index / capacity);
    const ringStart = ringIndex * capacity;
    const ringTotal = Math.min(capacity, Math.max(1, total - ringStart));
    const slotIndex = index - ringStart;
    const radiusX = Math.min(240, 140 + (ringIndex * 50));
    const radiusY = Math.min(180, 100 + (ringIndex * 38));
    const duration = 74 + (ringIndex * 18);
    const direction = ringIndex % 2 === 0 ? 1 : -1;
    const angle = (-Math.PI / 2)
      + (Math.PI * 2 * slotIndex / ringTotal)
      + (direction * elapsedSeconds * Math.PI * 2 / duration);
    return {
      x: Math.cos(angle) * radiusX,
      y: Math.sin(angle) * radiusY,
      ring: ringIndex + 1,
    };
  };

  const stopOrbitMotion = () => {
    if (orbitFrame != null) window.cancelAnimationFrame(orbitFrame);
    orbitFrame = null;
    orbitLastFrame = 0;
  };

  const startOrbitMotion = () => {
    if (reducedMotion.matches || !nodesEl?.children.length) {
      stopOrbitMotion();
      return;
    }
    if (orbitFrame != null) return;
    const tick = (timestamp) => {
      const focusPanelHidden = Boolean(nodesEl.closest("[data-view-panel]")?.hidden);
      const paused = document.hidden
        || focusPanelHidden;
      if (!orbitLastFrame) orbitLastFrame = timestamp;
      const delta = Math.min(50, Math.max(0, timestamp - orbitLastFrame));
      orbitLastFrame = timestamp;
      if (!paused) orbitClock += delta / 1000;
      const nodes = Array.from(nodesEl.querySelectorAll(".space-node[data-orbit-index]"));
      nodes.forEach((node) => {
        const position = orbitPosition(
          Number(node.dataset.orbitIndex || 0),
          Number(node.dataset.orbitTotal || nodes.length),
          orbitClock,
        );
        node.style.setProperty("--orbit-x", `${position.x.toFixed(2)}px`);
        node.style.setProperty("--orbit-y", `${position.y.toFixed(2)}px`);
      });
      orbitFrame = window.requestAnimationFrame(tick);
    };
    orbitFrame = window.requestAnimationFrame(tick);
  };

  const showFeedback = (message, actionLabel = "", action = null) => {
    if (!feedbackEl || !feedbackCopyEl || !feedbackActionEl) return;
    if (feedbackTimer) window.clearTimeout(feedbackTimer);
    feedbackCopyEl.textContent = message;
    feedbackActionEl.hidden = !actionLabel || typeof action !== "function";
    feedbackActionEl.textContent = actionLabel;
    feedbackActionEl.onclick = typeof action === "function" ? action : null;
    feedbackEl.hidden = false;
    feedbackTimer = window.setTimeout(() => { feedbackEl.hidden = true; }, action ? 9000 : 4200);
  };

  const requestJson = async (url, options = {}) => {
    const response = await fetch(url, { cache: "no-store", ...options });
    const data = await response.json().catch(() => ({}));
    if (!response.ok || (data.error && !data.thread_id)) throw new Error(data.error || `HTTP ${response.status}`);
    return data;
  };

  const workSessionRequest = async (path, method = "POST", body = null) => {
    const data = await requestJson(`/api/work-sessions${path}`, {
      method,
      headers: body ? { "Content-Type": "application/json" } : undefined,
      body: body ? JSON.stringify(body) : undefined,
    });
    return data.session;
  };

  const clearWorkSession = ({ keepTask = false } = {}) => {
    state.workSessionId = null;
    state.workSession = null;
    state.workSessionBusy = false;
    localStorage.removeItem(STORAGE.workSession);
    if (!keepTask) {
      state.activeTaskId = null;
      localStorage.removeItem(STORAGE.activeTask);
    }
  };

  const applyWorkSession = (session, { notifyAutoStop = true } = {}) => {
    if (!session) return;
    state.workSession = session;
    state.workSessionId = session.session_id;
    localStorage.setItem(STORAGE.workSession, session.session_id);
    if (session.task_id) {
      const matchingIndex = state.tasks.findIndex((task, index) => (
        taskKey(task, index) === String(session.task_id)
        || String(task.external_id || "") === String(session.task_id)
      ));
      if (matchingIndex >= 0) {
        state.activeTaskId = taskKey(state.tasks[matchingIndex], matchingIndex);
        localStorage.setItem(STORAGE.activeTask, state.activeTaskId);
      }
    }
    if (["ended", "auto_stopped"].includes(session.status)) {
      const autoStopped = session.status === "auto_stopped";
      clearWorkSession();
      if (autoStopped && notifyAutoStop && !state.autoStopReported) {
        state.autoStopReported = true;
        showFeedback("20分返事がなかったため、作業時間を自動停止しました。");
      }
    }
  };

  const sessionElapsedMs = () => {
    const session = state.workSession;
    if (!session?.started_at) return 0;
    const start = Date.parse(session.started_at);
    if (!Number.isFinite(start)) return 0;
    let end = Date.now();
    if (session.status === "paused" && session.paused_at) end = Date.parse(session.paused_at);
    if (["ended", "auto_stopped"].includes(session.status) && session.ended_at) end = Date.parse(session.ended_at);
    const pausedMs = Number(session.paused_total_seconds || 0) * 1000;
    return Math.max(0, end - start - pausedMs);
  };

  const formatElapsed = (milliseconds) => {
    const minutes = Math.max(0, Math.floor(milliseconds / 60000));
    const hours = Math.floor(minutes / 60);
    const rest = minutes % 60;
    return hours ? `${hours}時間${rest}分` : `${minutes}分`;
  };

  const restoreWorkSession = async () => {
    try {
      const session = await workSessionRequest("/active", "GET");
      if (session) applyWorkSession(session);
      else clearWorkSession();
    } catch (_error) {
      clearWorkSession();
    }
    renderAll();
  };

  const startTask = async (task, index = 0) => {
    if (state.workSessionBusy) return;
    state.workSessionBusy = true;
    renderAll();
    try {
      const key = taskKey(task, index);
      const sessionId = randomId();
      const session = await workSessionRequest("/start", "POST", {
        session_id: sessionId,
        task_id: key,
        task: text(task.title, "名称未設定タスク"),
        project_id: text(task.project_id, "") || null,
      });
      state.activeTaskId = key;
      state.workSessionId = sessionId;
      state.autoStopReported = false;
      localStorage.setItem(STORAGE.activeTask, key);
      localStorage.setItem(STORAGE.workSession, sessionId);
      applyWorkSession(session, { notifyAutoStop: false });
      selectProject(taskProject(task), { openFocus: false });
      showFeedback(`「${text(task.title, "タスク")}」の作業を開始しました。20分後に確認します。`);
    } catch (error) {
      showFeedback(`作業を開始できませんでした: ${error.message}`);
    } finally {
      state.workSessionBusy = false;
      renderAll();
    }
  };

  const startFreeformWork = async (taskTitle) => {
    if (state.workSessionBusy) return false;
    const title = text(taskTitle, "").replace(/[。！!]+$/g, "").trim();
    if (!title) return false;
    state.workSessionBusy = true;
    renderAll();
    try {
      if (state.workSessionId && state.workSession && !["ended", "auto_stopped"].includes(state.workSession.status)) {
        await workSessionRequest(`/${encodeURIComponent(state.workSessionId)}/end`).catch(() => null);
      }
      const sessionId = randomId();
      const session = await workSessionRequest("/start", "POST", { session_id: sessionId, task: title });
      state.activeTaskId = null;
      state.workSessionId = sessionId;
      state.autoStopReported = false;
      localStorage.removeItem(STORAGE.activeTask);
      localStorage.setItem(STORAGE.workSession, sessionId);
      applyWorkSession(session, { notifyAutoStop: false });
      renderAll();
      return true;
    } catch (error) {
      appendMessage("assistant", `作業を開始できませんでした: ${error.message}`);
      return false;
    } finally {
      state.workSessionBusy = false;
      renderAll();
    }
  };

  const normalizeWorkCommandTitle = (value) => String(value || "")
    .trim()
    .replace(/^「|」$/g, "")
    .replace(/(?:の)?作業$/u, "")
    .trim();

  const classifyWorkCommand = (message) => {
    const normalized = String(message || "").trim();
    if (!normalized) return null;
    if (/^(?:作業)?(?:再開|を再開|再開して|続き(?:から)?(?:やる|やろう|始める)|戻ろう)(?:[。！!\s]|$)/u.test(normalized)) return { kind: "resume" };
    if (/(?:今日は|きょうは)?(?:ここまで|この辺で)(?:にする|終わり|終了)?(?:[。！!\s]|$)|^(?:作業を)?(?:終了|終わり|終わる)(?:[。！!\s]|$)/u.test(normalized)) return { kind: "end" };
    if (/(?:一旦|いったん|少し|ちょっと).*(?:止める|止めよう|停止|休憩)|(?:作業を|作業は).*(?:止める|停止|休憩)|^(?:止める|停止して|休憩する)(?:[。！!\s]|$)/u.test(normalized)) return { kind: "pause" };

    const patterns = [
      /^(.{1,120}?)(?:の)?作業(?:を)?(?:始める|開始する|開始して|始めて|する|やる|やろう|中にして)(?:[。！!\s]|$)/u,
      /^(.{1,120}?)(?:を|から)(?:やる|やろう|始める|開始する|開始して)(?:[。！!\s]|$)/u,
      /^(.{1,120}?)作業中にして(?:[。！!\s]|$)/u,
    ];
    for (const pattern of patterns) {
      const match = normalized.match(pattern);
      if (!match) continue;
      const title = normalizeWorkCommandTitle(match[1]);
      if (title) return { kind: "start", title };
    }
    return null;
  };

  const resolveTaskFromWorkTitle = (title) => {
    const needle = String(title || "").trim().toLocaleLowerCase("ja");
    if (!needle) return null;
    const exact = openTasks().find((task) => text(task.title, "").toLocaleLowerCase("ja") === needle);
    if (exact) return exact;
    const partial = openTasks().filter((task) => {
      const candidate = text(task.title, "").toLocaleLowerCase("ja");
      return candidate.includes(needle) || needle.includes(candidate);
    });
    return partial.length === 1 ? partial[0] : null;
  };

  const handleWorkCommand = async (command) => {
    if (!command) return false;
    if (command.kind === "start") {
      const matchedTask = resolveTaskFromWorkTitle(command.title);
      if (matchedTask) {
        await startTask(matchedTask, state.tasks.indexOf(matchedTask));
        appendMessage("assistant", `了解！「${text(matchedTask.title, command.title)}」を作業中にしたよ。`);
      } else if (await startFreeformWork(command.title)) {
        appendMessage("assistant", `了解！「${command.title}」を作業中にしたよ。`);
      }
      return true;
    }
    if (!state.workSessionId || !state.workSession) {
      appendMessage("assistant", "いま進行中の作業はないよ。作業名を入れて「○○作業する」と送ってね。");
      return true;
    }
    if (command.kind === "pause") {
      if (state.workSession.status === "paused") appendMessage("assistant", "いまの作業はすでに一時停止中だよ。");
      else {
        await updateWorkSession("pause");
        appendMessage("assistant", "作業を一時停止したよ。");
      }
      return true;
    }
    if (command.kind === "resume") {
      if (state.workSession.status !== "paused") appendMessage("assistant", "いまの作業はすでに進行中だよ。");
      else {
        await updateWorkSession("resume");
        appendMessage("assistant", "同じ作業を再開したよ。");
      }
      return true;
    }
    if (command.kind === "end") {
      const taskTitle = state.workSession.task || activeTask()?.title || "作業";
      const elapsed = formatElapsed(sessionElapsedMs());
      await updateWorkSession("end");
      appendMessage("assistant", `「${taskTitle}」を終了したよ。${elapsed}おつかれ！`);
      return true;
    }
    return false;
  };

  const updateWorkSession = async (action) => {
    if (!state.workSessionId || state.workSessionBusy) return;
    state.workSessionBusy = true;
    renderAll();
    try {
      const session = await workSessionRequest(`/${encodeURIComponent(state.workSessionId)}/${action}`);
      applyWorkSession(session, { notifyAutoStop: false });
      const labels = {
        respond: "続行しました。20分後にもう一度確認します。",
        pause: "作業を一時停止しました。",
        resume: "作業を再開しました。",
        end: "作業を終了しました。",
      };
      showFeedback(labels[action] || "作業状態を更新しました。");
      if (action === "end") clearWorkSession();
    } catch (error) {
      showFeedback(`作業状態を更新できませんでした: ${error.message}`);
    } finally {
      state.workSessionBusy = false;
      renderAll();
    }
  };

  const pollWorkSession = async () => {
    if (state.workSessionBusy) return;
    try {
      const session = await workSessionRequest("/active", "GET");
      if (session) applyWorkSession(session);
      else clearWorkSession();
      renderActive();
    } catch (_error) {
      clearWorkSession();
      renderActive();
    }
    renderCurrentDetail({ force: false });
  };

  const selectTask = (task, index = 0) => {
    state.selectedTaskId = taskKey(task, index);
    if (taskProject(task) !== state.selectedProject) {
      state.selectedProject = taskProject(task);
      localStorage.setItem(STORAGE.selectedProject, state.selectedProject);
    }
    renderOrbit();
    renderProjectControls();
    renderCurrentDetail();
  };

  const updateOverviewSelectionUI = (selectedKey) => {
    if (!constellationGridEl) return;
    constellationGridEl.querySelectorAll(".is-selected").forEach((el) => {
      if (el.dataset.taskId !== selectedKey && el.dataset.rootTaskId !== selectedKey) {
        el.classList.remove("is-selected");
        if (el.hasAttribute("aria-pressed")) el.setAttribute("aria-pressed", "false");
      }
    });
    if (selectedKey) {
      constellationGridEl.querySelectorAll(`[data-task-id="${CSS.escape(selectedKey)}"], [data-root-task-id="${CSS.escape(selectedKey)}"]`).forEach((el) => {
        el.classList.add("is-selected");
        if (el.hasAttribute("aria-pressed")) el.setAttribute("aria-pressed", "true");
      });
    }
  };

  const selectOverviewTask = (task, index = 0) => {
    const key = taskKey(task, index);
    const openDetail = state.overviewSelectionId === key && panels.some(panel => panel.dataset.viewPanel === "tasks" && !panel.hidden);
    selectTask(task, index);
    state.overviewSelectionId = key;
    updateOverviewSelectionUI(key);
    if (window.PetitUnivSpace?.focusTask) {
      window.PetitUnivSpace.focusTask(key);
    }
    showFeedback(`「${text(task.title, "タスク")}」を選択しました。`);
    if (openDetail) {
      window.PetitAppShell?.activateView("univ", { mode: "focus", taskId: key, openDetail: true });
    }
  };

  const renderProjectControls = () => {
    const names = projectNames();
    if (focusProjectNameEl) focusProjectNameEl.textContent = state.selectedProject || "Projectなし";
    if (focusProjectSelectEl) {
      const currentValue = state.selectedProject;
      focusProjectSelectEl.replaceChildren();
      names.forEach((project) => {
        const option = document.createElement("option");
        option.value = project;
        option.textContent = project;
        focusProjectSelectEl.appendChild(option);
      });
      focusProjectSelectEl.disabled = !names.length;
      if (names.includes(currentValue)) focusProjectSelectEl.value = currentValue;
    }
    byId("focus-project-prev").disabled = names.length < 2;
    byId("focus-project-next").disabled = names.length < 2;
  };

  const renderOrbit = () => {
    const visible = focusTasks();
    const visibleKeys = new Set(visible.map((task) => taskKey(task, state.tasks.indexOf(task))));
    const existingNodes = new Map(
      Array.from(nodesEl.querySelectorAll(":scope > .space-node[data-task-id]"))
        .map((node) => [node.dataset.taskId, node]),
    );
    existingNodes.forEach((node, key) => {
      if (!visibleKeys.has(key)) node.remove();
    });
    focusEmptyEl.hidden = visible.length > 0;
    visible.forEach((task, index) => {
      const key = taskKey(task, state.tasks.indexOf(task));
      const status = normalizeStatus(task.status).toLowerCase();
      const sync = syncClass(task);
      let button = existingNodes.get(key);
      if (!button) {
        button = document.createElement("button");
        button.type = "button";
        button.dataset.taskId = key;
        const label = document.createElement("span");
        label.className = "space-node__label";
        button.appendChild(label);
        nodesEl.appendChild(button);
      }
      button.className = [
        "space-node",
        `space-node--${isHigh(task) ? "high" : (isLow(task) ? "low" : "mid")}`,
        ["waiting", "blocked"].includes(status) ? "space-node--waiting" : "",
        key === state.activeTaskId && state.workSession ? "space-node--active" : "",
        key === state.selectedTaskId ? "is-selected" : "",
        sync === "failed" ? "space-node--failed" : sync === "conflict" ? "space-node--conflict" : "",
      ].filter(Boolean).join(" ");
      const position = orbitPosition(index, visible.length, orbitClock);
      button.style.setProperty("--orbit-x", `${position.x.toFixed(2)}px`);
      button.style.setProperty("--orbit-y", `${position.y.toFixed(2)}px`);
      button.dataset.orbitIndex = String(index);
      button.dataset.orbitTotal = String(visible.length);
      button.dataset.orbitRing = String(position.ring);
      button.setAttribute("role", "listitem");
      button.setAttribute("aria-label", `${text(task.title, "タスク")}を選択`);
      const label = button.querySelector(".space-node__label");
      label.textContent = text(task.title, "名称未設定");
      button.onclick = () => selectTask(task, state.tasks.indexOf(task));
    });

    const project = state.selectedProject || "Projectなし";
    objectiveNodeEl.querySelector(".space-node__label").textContent = project;
    focusTitleEl.textContent = project;
    startOrbitMotion();
  };

  const taskMutation = async (task, operation) => {
    const id = taskNumericId(task);
    if (id == null) {
      showFeedback("このタスクは直接操作できません。PETITへ相談してください。");
      return;
    }
    if (state.busyTaskIds.has(id)) return;
    state.busyTaskIds.add(id);
    renderAll();
    try {
      await operation(id);
    } finally {
      state.busyTaskIds.delete(id);
      renderAll();
    }
  };

  const reopenTaskById = async (id, title) => {
    await requestJson(`/api/notifications/tasks/${encodeURIComponent(id)}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ status: "Yet", resolve_notification: false }),
    });
    showFeedback(`「${text(title, "タスク")}」を未完了に戻しました。`);
    await loadUniverse();
  };

  const completeTask = async (task) => taskMutation(task, async (id) => {
    const key = taskKey(task, state.tasks.indexOf(task));
    if (key === state.activeTaskId && state.workSessionId) await updateWorkSession("end");
    await requestJson(`/api/notifications/tasks/${encodeURIComponent(id)}/complete`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ resolve_notification: false }),
    });
    await animateTaskExit(task);
    const title = text(task.title, "タスク");
    showFeedback(`「${title}」を完了しました。`, "元に戻す", async () => {
      feedbackActionEl.disabled = true;
      try {
        await reopenTaskById(id, title);
      } catch (error) {
        showFeedback(`未完了へ戻せませんでした: ${error.message}`);
      } finally {
        feedbackActionEl.disabled = false;
      }
    });
    await loadUniverse();
  }).catch((error) => showFeedback(`完了にできませんでした: ${error.message}`));

  const toggleTaskBucket = async (task) => taskMutation(task, async (id) => {
    const nextPriority = isLow(task) ? "High" : "Low";
    await requestJson(`/api/notifications/tasks/${encodeURIComponent(id)}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ priority: nextPriority, resolve_notification: false }),
    });
    showFeedback(nextPriority === "High" ? "重要なタスクへ移しました。" : "あとでやりたいことへ移しました。");
    await loadUniverse();
  }).catch((error) => showFeedback(`分類を変更できませんでした: ${error.message}`));

  const renderDetailEmpty = () => {
    delete detailPanelEl.dataset.taskId;
    detailPanelEl.innerHTML = '<div class="detail-panel__empty"><span class="eyebrow">TASK DETAIL</span><h2>タスクを選択</h2><p>星または一覧のタスクを選ぶと詳細を確認できます。時間計測は「作業開始」を押したときだけ始まります。</p></div>';
  };

  const renderDetail = (task, index = 0) => {
    detailPanelEl.dataset.taskId = taskKey(task, index);
    detailPanelEl.replaceChildren();
    const fragment = detailTemplate.content.cloneNode(true);
    fragment.querySelector('[data-detail="title"]').textContent = text(task.title, "名称未設定");
    fragment.querySelector('[data-detail="status"]').textContent = isDone(task) ? "完了" : ({ Yet: "未着手", Now: "進行中" }[normalizeStatus(task.status)] || normalizeStatus(task.status));
    fragment.querySelector('[data-detail="bucket"]').textContent = isLow(task) ? "あとで" : (isHigh(task) ? "重要" : "通常");
    fragment.querySelector('[data-detail="due"]').textContent = text(task.due_date, "期限なし");
    const priorityEl = fragment.querySelector('[data-detail="priority"]');
    if (priorityEl) priorityEl.textContent = ({ High: "高", Mid: "通常", Low: "低" }[task.priority] || "通常");
    const areaEl = fragment.querySelector('[data-detail="area"]');
    if (areaEl) areaEl.textContent = ({ personal: "個人", group: "グループ", university: "大学", work: "仕事" }[task.area] || text(task.area, "未設定"));
    fragment.querySelector('[data-detail="project"]').textContent = taskProject(task);
    fragment.querySelector('[data-detail="reason"]').textContent = text(task.reason || task.summary, "メモはありません。");
    const sync = syncClass(task);
    const syncEl = fragment.querySelector('[data-detail="sync"]');
    syncEl.textContent = sync === "synced" ? "" : `同期状態: ${sync}`;
    syncEl.hidden = sync === "synced";

    const editToggleBtn = fragment.querySelector('[data-action="toggle-edit"]');
    const cancelEditBtn = fragment.querySelector('[data-action="cancel-edit"]');
    const readViews = fragment.querySelectorAll('[data-detail-view="read"]');
    const editForm = fragment.querySelector('[data-detail-form]');

    if (editForm) {
      const titleInput = editForm.querySelector('input[name="title"]');
      const statusSelect = editForm.querySelector('select[name="status"]');
      const dueInput = editForm.querySelector('input[name="due_date"]');
      const prioritySelect = editForm.querySelector('select[name="priority"]');
      const areaSelect = editForm.querySelector('select[name="area"]');
      const reasonTextarea = editForm.querySelector('textarea[name="reason"]');

      if (titleInput) titleInput.value = task.title || "";
      if (statusSelect) statusSelect.value = normalizeStatus(task.status);
      if (dueInput) dueInput.value = task.due_date || "";
      if (prioritySelect) prioritySelect.value = task.priority || "Mid";
      if (areaSelect) areaSelect.value = task.area || "";
      if (reasonTextarea) reasonTextarea.value = task.reason || task.summary || "";

      const setEditMode = (editing) => {
        readViews.forEach((node) => { node.hidden = editing; });
        editForm.hidden = !editing;
        if (editToggleBtn) editToggleBtn.hidden = editing;
        const parentField = fragment.querySelector(".detail-parent-field") || detailPanelEl.querySelector(".detail-parent-field");
        if (parentField) parentField.hidden = !editing;
      };

      editToggleBtn?.addEventListener("click", () => setEditMode(true));
      setEditMode(false);
      cancelEditBtn?.addEventListener("click", () => setEditMode(false));
      editForm.addEventListener("submit", async (event) => {
        event.preventDefault();
        const id = taskNumericId(task);
        if (id == null || state.busyTaskIds.has(id)) return;
        const body = {
          title: String(titleInput?.value || "").trim(),
          status: String(statusSelect?.value || "").trim(),
          due_date: String(dueInput?.value || "").trim() || null,
          priority: String(prioritySelect?.value || "").trim(),
          area: String(areaSelect?.value || "").trim() || null,
          reason: String(reasonTextarea?.value || "").trim() || null,
          resolve_notification: false,
        };
        if (!body.title) {
          showFeedback("タスク名を入力してください。");
          return;
        }
        state.busyTaskIds.add(id);
        editForm.querySelectorAll("button, input, select, textarea").forEach((node) => { node.disabled = true; });
        try {
          await requestJson(`/api/notifications/tasks/${encodeURIComponent(id)}`, {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(body),
          });
          showFeedback(`「${body.title}」を更新しました。`);
          await loadUniverse();
        } catch (error) {
          showFeedback(`更新できませんでした: ${error.message}`);
        } finally {
          state.busyTaskIds.delete(id);
        }
      });
    }

    const completeBtn = fragment.querySelector('[data-action="complete"]');
    const bucketBtn = fragment.querySelector('[data-action="bucket"]');
    const startBtn = fragment.querySelector('[data-action="activate"]');
    const numericId = taskNumericId(task);
    const isBusy = numericId != null && state.busyTaskIds.has(numericId);
    completeBtn.disabled = numericId == null || isBusy;
    bucketBtn.disabled = numericId == null || isBusy;
    bucketBtn.textContent = isLow(task) ? "重要へ戻す" : "あとでに移す";
    startBtn.disabled = state.workSessionBusy;
    startBtn.textContent = taskKey(task, index) === state.activeTaskId && state.workSession ? "作業中" : "作業開始";
    completeBtn.addEventListener("click", () => completeTask(task));
    bucketBtn.addEventListener("click", () => toggleTaskBucket(task));
    startBtn.addEventListener("click", () => startTask(task, index));

    detailPanelEl.appendChild(fragment);
  };

  const filteredTasks = () => state.filter === "low" ? lowTasks() : highTasks();

  const appendCell = (row, value, className = "") => {
    const cell = document.createElement("td");
    cell.className = className;
    cell.textContent = text(value);
    row.appendChild(cell);
    return cell;
  };

  const renderTaskTable = () => {
    taskTableBodyEl.replaceChildren();
    const rows = sortedTasks(filteredTasks());
    byId("task-view-title").textContent = state.filter === "low" ? "あとでやりたいこと" : "重要なタスク";
    byId("task-view-copy").textContent = state.filter === "low"
      ? "あとで取り組むタスク。1回押して選択、もう1回で惑星の詳細を開きます。"
      : "重要なタスク。1回押して選択、もう1回で惑星の詳細を開きます。";
    byId("task-view-count").textContent = `${rows.length}件`;

    if (!rows.length) {
      const row = document.createElement("tr");
      const cell = document.createElement("td");
      cell.colSpan = 5;
      cell.className = "task-table__empty";
      cell.textContent = state.filter === "low" ? "あとでやりたいことはありません。" : "重要なタスクはありません。";
      row.appendChild(cell);
      taskTableBodyEl.appendChild(row);
      return;
    }

    rows.forEach((task) => {
      const row = document.createElement("tr");
      const actionCell = document.createElement("td");
      const complete = document.createElement("button");
      complete.type = "button";
      complete.className = "task-check";
      complete.setAttribute("aria-label", `${text(task.title, "タスク")}を完了にする`);
      complete.textContent = "✓";
      const numericId = taskNumericId(task);
      complete.disabled = numericId == null || state.busyTaskIds.has(numericId);
      complete.addEventListener("click", (event) => {
        event.stopPropagation();
        completeTask(task);
      });
      actionCell.appendChild(complete);
      row.appendChild(actionCell);
      appendCell(row, task.title, "task-table__title");
      const dueCell = appendCell(row, task.due_date, "task-table__due");
      const today = new Date().toLocaleDateString("sv-SE", { timeZone: "Asia/Tokyo" });
      const due = String(task.due_date || "").slice(0, 10);
      const gap = (Date.parse(`${due}T00:00:00+09:00`) - Date.parse(`${today}T00:00:00+09:00`)) / 86400000;
      const dueState = gap < 0 ? "overdue" : gap === 0 ? "today" : gap <= 3 ? "soon" : "";
      row.dataset.dueState = dueState;
      dueCell.dataset.date = due;
      if (dueState) {
        const badge = document.createElement("small");
        badge.className = "task-due-badge";
        badge.textContent = { overdue: "期限切れ", today: "今日", soon: "まもなく" }[dueState];
        dueCell.appendChild(badge);
      }
      appendCell(row, taskProject(task));
      const syncCell = document.createElement("td");
      const sync = syncClass(task);
      const syncLabel = document.createElement("span");
      syncLabel.className = `status-dot status-dot--${sync}`;
      syncLabel.textContent = sync === "synced" ? "済" : sync;
      syncCell.appendChild(syncLabel);
      row.appendChild(syncCell);
      row.addEventListener("click", () => {
        selectOverviewTask(task, state.tasks.indexOf(task));
      });
      row.tabIndex = 0;
      const selected = state.overviewSelectionId === taskKey(task, state.tasks.indexOf(task));
      row.classList.toggle("is-selected", selected);
      row.setAttribute("aria-selected", String(selected));
      row.addEventListener("keydown", (event) => {
        if (event.target !== row) return;
        if (!["Enter", " "].includes(event.key)) return;
        event.preventDefault();
        selectOverviewTask(task, state.tasks.indexOf(task));
      });
      taskTableBodyEl.appendChild(row);
    });
  };

  const createSatelliteNode = (task, parentTask) => {
    const button = document.createElement("button");
    button.type = "button";
    const index = state.tasks.indexOf(task);
    const key = taskKey(task, index);
    button.className = [
      "universe-task",
      "univ-satellite",
      `universe-task--${isHigh(task) ? "high" : (isLow(task) ? "low" : "mid")}`,
      key === state.activeTaskId && state.workSession ? "space-node--active" : "",
      key === state.selectedTaskId ? "is-selected" : "",
    ].filter(Boolean).join(" ");
    button.dataset.taskId = key;
    button.dataset.priority = isHigh(task) ? "high" : (isLow(task) ? "low" : "mid");
    const satelliteDueState = dueStateOf(task);
    if (satelliteDueState) button.dataset.dueState = satelliteDueState;
    const selected = state.overviewSelectionId === key;
    button.classList.toggle("is-selected", selected);
    button.setAttribute("aria-pressed", String(selected));

    const title = document.createElement("span");
    title.className = "universe-task__title";
    title.textContent = text(task.title, "名称未設定");
    button.appendChild(title);

    button.addEventListener("click", (event) => {
      event.stopPropagation();
      selectOverviewTask(task, index);
    });
    return button;
  };

  const renderConstellations = () => {
    constellationGridEl.replaceChildren();
    const groups = projectGroups();
    universeSummaryEl.textContent = `Core · ${groups.length} Project · ${openTasks().length} Task`;

    if (!groups.length) {
      const empty = document.createElement("p");
      empty.className = "constellation-empty";
      empty.textContent = "未完了タスクがあるProjectはありません。";
      constellationGridEl.appendChild(empty);
      return;
    }

    // Ensure Core planet exists at top of grid
    const core = document.createElement("div");
    core.className = "life-map__core univ-core-planet";
    core.setAttribute("role", "button");
    core.setAttribute("tabindex", "0");
    core.setAttribute("aria-label", "Core overviewへ戻る");
    core.innerHTML = '<span class="eyebrow">YOUR CORE</span><strong>CORE</strong><small>Core Overview</small>';
    core.addEventListener("click", () => {
      if (window.PetitUnivSpace?.reset) {
        window.PetitUnivSpace.reset();
      }
    });
    constellationGridEl.appendChild(core);

    groups.forEach((group, groupIndex) => {
      const system = document.createElement("div");
      system.className = "univ-task-system";
      system.dataset.univProject = group.project;
      system.dataset.area = String(group.area || "unsorted").toLowerCase();
      system.dataset.univVariant = String(groupIndex % 5);

      const rootTask = group.tasks.find(isRootTask) || group.tasks[0];
      const rootKey = rootTask ? taskKey(rootTask, state.tasks.indexOf(rootTask)) : "";
      if (rootTask) system.dataset.rootTaskId = rootKey;
      if (group.project === state.selectedProject) system.classList.add("is-selected");

      const header = document.createElement("button");
      header.type = "button";
      const planetPriority = rootTask ? (isHigh(rootTask) ? "high" : isLow(rootTask) ? "low" : "mid") : "mid";
      header.className = `univ-task-planet univ-task-planet--${planetPriority}`;
      if (rootKey) header.dataset.taskId = rootKey;
      header.dataset.priority = planetPriority;
      const planetDueState = rootTask ? dueStateOf(rootTask) : "";
      if (planetDueState) header.dataset.dueState = planetDueState;

      const rootSelected = Boolean(rootKey && state.overviewSelectionId === rootKey);
      header.classList.toggle("is-selected", rootSelected);
      header.setAttribute("aria-pressed", String(rootSelected));

      const headingWrap = document.createElement("span");
      headingWrap.className = "constellation-card__heading";
      const eyebrow = document.createElement("span");
      eyebrow.className = "eyebrow";
      eyebrow.textContent = group.project;
      const heading = document.createElement("strong");
      heading.textContent = rootTask ? text(rootTask.title, group.project) : group.project;
      headingWrap.append(eyebrow, heading);

      const childTasks = group.tasks.filter((t) => t !== rootTask);
      const counts = document.createElement("span");
      counts.className = "constellation-card__counts";
      counts.textContent = `${childTasks.length} satellite${childTasks.length === 1 ? "" : "s"}`;

      header.append(headingWrap, counts);
      header.addEventListener("click", (event) => {
        event.stopPropagation();
        if (rootTask) selectOverviewTask(rootTask, state.tasks.indexOf(rootTask));
        else selectProject(group.project, { openFocus: false });
      });

      system.appendChild(header);

      const satelliteList = document.createElement("div");
      satelliteList.className = "universe-task-list";
      childTasks.forEach((satelliteTask) => {
        satelliteList.appendChild(createSatelliteNode(satelliteTask, rootTask));
      });
      system.appendChild(satelliteList);

      constellationGridEl.appendChild(system);
    });

    window.dispatchEvent(new CustomEvent("petit:universe-rendered"));
  };

  const detailDisplayState = () => {
    const view = panels.find((panel) => !panel.hidden)?.dataset.viewPanel;
    if (["universe", "focus"].includes(view)) {
      return { mode: "selection", task: selectedTask(), session: null };
    }
    const session = state.workSession;
    if (!session || !["active", "paused"].includes(session.status)) {
      return { mode: "work", task: null, session: null };
    }
    // The server session owns the identity. Cached activeTaskId can be stale
    // when a session has no task_id or its task is absent from the current list.
    const task = session.task_id == null ? null : state.tasks.find((candidate, index) => (
      taskKey(candidate, index) === String(session.task_id)
      || String(candidate.external_id || "") === String(session.task_id)
    )) || null;
    return { mode: "work", task, session };
  };

  let detailDisplaySignature = "";
  const renderCurrentDetail = ({ force = true } = {}) => {
    const display = detailDisplayState();
    const signature = JSON.stringify({
      mode: display.mode,
      task: display.task,
      session: display.session && {
        id: display.session.session_id, status: display.session.status,
        task_id: display.session.task_id, task: display.session.task,
      },
    });
    if (!force && signature === detailDisplaySignature) return;
    detailDisplaySignature = signature;
    detailPanelEl.dataset.detailMode = display.mode;
    if (display.task) {
      renderDetail(display.task, state.tasks.indexOf(display.task));
    } else if (display.mode === "selection") {
      renderDetailEmpty();
    } else {
      // Free-form sessions still have a name, but must not inherit another
      // task's edit/complete actions simply because that task was selected.
      delete detailPanelEl.dataset.taskId;
      const empty = document.createElement("div");
      empty.className = "detail-panel__empty";
      const label = document.createElement("span");
      label.className = "eyebrow";
      label.textContent = "TASK DETAIL";
      const title = document.createElement("h2");
      title.dataset.detail = "title";
      title.textContent = display.session ? text(display.session.task, "作業中のタスク") : "作業中のタスクはありません";
      const copy = document.createElement("p");
      copy.textContent = display.session
        ? (display.session.status === "paused" ? "この作業は一時停止中です。" : "この作業を計測中です。")
        : "Univでタスクの作業を開始すると、ここに表示されます。";
      empty.append(label, title, copy);
      detailPanelEl.replaceChildren(empty);
    }
  };

  const renderActive = () => {
    const task = activeTask();
    const session = state.workSession;
    const workingId = workingTaskId();
    for (const node of document.querySelectorAll(".space-node[data-task-id], .universe-task[data-task-id], .univ-task-planet[data-task-id], .univ-webgl-label[data-task-id]")) {
      const working = workingId != null && node.dataset.taskId === String(workingId);
      node.classList.toggle("is-working", working);
      node.classList.toggle("space-node--active", working);
      if (working) node.setAttribute("aria-label", `${task?.title || session.task || "タスク"} · 作業中`);
      else if (node.getAttribute("aria-label")?.endsWith(" · 作業中")) node.removeAttribute("aria-label");
    }
    document.dispatchEvent(new CustomEvent("petit:working-task", { detail: { taskId: workingId } }));
    if (!session) {
      activeLabelEl.textContent = "作業は開始されていません";
      activeElapsedEl.textContent = "0分";
      workSessionStateEl.textContent = "タスクを選択しただけでは時間は増えません。";
      workContinueEl.hidden = true;
      workPauseEl.hidden = true;
      workEndEl.hidden = true;
      return;
    }

    activeLabelEl.textContent = task?.title || session.task || "作業中";
    activeElapsedEl.textContent = formatElapsed(sessionElapsedMs());
    const awaiting = Boolean(session.awaiting_response_since);
    const paused = session.status === "paused";
    workSessionStateEl.textContent = awaiting
      ? "20分経過しました。続けているか確認中です。返事がなければ20分後に停止します。"
      : (paused ? "一時停止中" : "計測中 · 20分ごとに継続確認します");
    workContinueEl.hidden = !awaiting;
    workPauseEl.hidden = false;
    workPauseEl.textContent = paused ? "再開" : "一時停止";
    workEndEl.hidden = false;
    workContinueEl.disabled = state.workSessionBusy;
    workPauseEl.disabled = state.workSessionBusy;
    workEndEl.disabled = state.workSessionBusy;
  };

  const renderSync = () => {
    const [label, status] = aggregateSync();
    syncPillEl.textContent = label;
    syncPillEl.dataset.state = status;
    syncPillEl.hidden = status === "synced";
  };

  const renderAll = () => {
    ensureSelectedProject();
    renderProjectControls();
    renderOrbit();
    renderTaskTable();
    renderConstellations();
    renderActive();
    renderSync();
    renderCurrentDetail();
  };

  const normalizeTaskRows = (tasks) => {
    const rows = Array.isArray(tasks) ? tasks : [];
    return rows.map((task, index) => ({
      ...task,
      id: task.id || task.external_id || `task-${index}`,
      sync_status: task.sync_status || "synced",
    }));
  };

  const loadUniverse = async ({ focusTaskId = "", openFocus = false } = {}) => {
    const refresh = byId("refresh-universe");
    const loadingPanels = document.querySelectorAll('[data-view-panel="universe"], [data-view-panel="tasks"]');
    if (refresh) refresh.disabled = true;
    loadingPanels.forEach((panel) => panel.setAttribute("aria-busy", "true"));
    syncPillEl.dataset.state = "loading";
    try {
      const briefing = await requestJson("/api/briefing");
      state.briefing = briefing;
      let tasks = normalizeTaskRows(briefing.tasks);
      try {
        const allData = await requestJson("/api/notifications/tasks?priority=all&limit=500");
        tasks = normalizeTaskRows(allData.tasks || []);
      } catch (allTaskError) {
        console.warn("PETIT Universe all-task fallback", allTaskError);
        try {
          const [highData, lowData] = await Promise.all([
            requestJson("/api/notifications/tasks?priority=high&limit=200"),
            requestJson("/api/notifications/tasks?priority=low&limit=200"),
          ]);
          tasks = normalizeTaskRows([...(highData.tasks || []), ...(lowData.tasks || [])]);
        } catch (taskListError) {
          console.warn("PETIT Universe task list fallback", taskListError);
        }
      }
      state.tasks = tasks;
      document.dispatchEvent(new CustomEvent("petit:tasks-updated", { detail: { tasks: [...state.tasks] } }));
      if (state.selectedTaskId && !selectedTask()) state.selectedTaskId = null;
      if (state.activeTaskId && !activeTask()) {
        state.activeTaskId = null;
        localStorage.removeItem(STORAGE.activeTask);
      }
      ensureSelectedProject();
      const requestedTask = focusTaskId
        ? state.tasks.find((task, index) => taskKey(task, index) === String(focusTaskId))
        : null;
      if (requestedTask) {
        state.selectedProject = taskProject(requestedTask);
        state.selectedTaskId = taskKey(requestedTask, state.tasks.indexOf(requestedTask));
        localStorage.setItem(STORAGE.selectedProject, state.selectedProject);
      }
      if (!state.selectedTaskId) {
        const first = focusTasks()[0] || projectTasks()[0] || null;
        if (first) state.selectedTaskId = taskKey(first, state.tasks.indexOf(first));
      }
      renderAll();
      if (requestedTask && openFocus) switchView("focus");
    } catch (error) {
      focusTitleEl.textContent = "タスクを読み込めませんでした";
      objectiveNodeEl.querySelector(".space-node__label").textContent = "再読み込みしてね";
      syncPillEl.hidden = false;
      syncPillEl.textContent = "取得失敗";
      syncPillEl.dataset.state = "error";
      console.error("PETIT Universe load failed", error);
    } finally {
      if (refresh) refresh.disabled = false;
      loadingPanels.forEach((panel) => panel.removeAttribute("aria-busy"));
    }
  };

  const focusTaskById = async (id, { refresh = false } = {}) => {
    const key = String(id || "");
    if (!key) return false;
    if (refresh) {
      await loadUniverse({ focusTaskId: key, openFocus: true });
      return Boolean(selectedTask());
    }
    const task = state.tasks.find((candidate, index) => taskKey(candidate, index) === key);
    if (!task) return false;
    selectTask(task, state.tasks.indexOf(task));
    switchView("focus");
    return true;
  };

  window.PetitUniverse = {
    workingTask: workingTaskId,
    focusTask: (id) => focusTaskById(id),
    selectTask: (id) => {
      const key = String(id || "");
      const index = state.tasks.findIndex((candidate, candidateIndex) => taskKey(candidate, candidateIndex) === key);
      const task = index >= 0 ? state.tasks[index] : null;
      if (!task) return false;
      selectTask(task, index);
      state.overviewSelectionId = key;
      updateOverviewSelectionUI(key);
      return true;
    },
    refreshAndFocusTask: (id) => focusTaskById(id, { refresh: true }),
    tasks: () => [...state.tasks],
    history: () => [...state.history],
  };

  let isRestoringHistory = false;
  let activeChatStopHandler = null;
  const chatPromptBox = (chatFormEl && chatInputEl && window.PetitChatMotion)
    ? window.PetitChatMotion.createPromptBox({
        form: chatFormEl,
        textarea: chatInputEl,
        submitBtn: chatFormEl.querySelector('[type="submit"]'),
        maxHeight: 180,
        minHeight: 44,
        enableMorph: true,
        onStop: () => {
          if (typeof activeChatStopHandler === "function") activeChatStopHandler();
        },
      })
    : null;

  const appendMessage = (role, message, actions = [], developmentJobId = null) => {
    const item = document.createElement("div");
    item.className = `message message--${role}`;
    const rawText = String(message ?? "");
    item.dataset.rawMessage = rawText;
    const copy = document.createElement("div");
    copy.className = "message-body";
    if (role === "assistant" && window.PetitMarkdown && rawText) {
      copy.classList.add("petit-markdown");
      copy.innerHTML = window.PetitMarkdown.render(rawText);
    } else {
      copy.textContent = rawText;
    }
    item.appendChild(copy);

    if (role === "assistant" && rawText.trim() && window.PetitMarkdown?.createCopyButton) {
      const footer = document.createElement("div");
      footer.className = "message-footer";
      const copyBtn = window.PetitMarkdown.createCopyButton(() => item.dataset.rawMessage || copy.textContent || "", {
        ariaLabel: "回答をコピー",
      });
      if (copyBtn) {
        footer.appendChild(copyBtn);
        item.appendChild(footer);
      }
    }

    for (const action of actions) {
      if (document.querySelector('[data-approval-id="' + action.approval_id + '"]')) continue;
      const controls = document.createElement("div");
      controls.dataset.approvalId = action.approval_id;
      controls.className = "chat-actions";
      const description = document.createElement("small");
      description.textContent = action.name === "complete_task"
        ? `完了: ${text(action.arguments?.title_query || action.arguments?.task_id, "対象タスク")}`
        : `${action.name}を実行します`;
      const exact = document.createElement('pre'); exact.className = 'action-preview';
      exact.textContent = action.preview || JSON.stringify(action.arguments || {}, null, 2);
      exact.style.cssText = 'white-space:pre-wrap;overflow-wrap:anywhere;max-height:180px;overflow:auto';
      const approve = document.createElement("button");
      approve.type = "button";
      approve.textContent = action.name === "complete_task" ? "完了にする" : "実行する";
      const cancel = document.createElement("button");
      cancel.type = "button";
      cancel.textContent = "キャンセル";
      approve.addEventListener("click", () => decideAction(action.approval_id, true, controls, action));
      cancel.addEventListener("click", () => decideAction(action.approval_id, false, controls, action));
      controls.append(description, exact, approve, cancel);
      item.appendChild(controls);
    }

    messagesEl.appendChild(item);
    if (!isRestoringHistory && window.PetitChatMotion) {
      window.PetitChatMotion.animateMessageIn(item, role === "user");
    }
    if (developmentJobId) window.PetitDevelopment?.attachProposal(item, developmentJobId);
    messagesEl.scrollTop = messagesEl.scrollHeight;
    return item;
  };

  const decideAction = async (approvalId, approved, controls, action = null) => {
    controls.querySelectorAll("button").forEach((button) => { button.disabled = true; });
    try {
      const data = await requestJson(`/api/actions/${encodeURIComponent(approvalId)}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ approved }),
      });
      if (approved && action?.name === "complete_task") {
        const requestedId = String(action.arguments?.task_id || "");
        const titleQuery = String(action.arguments?.title_query || "").trim().toLocaleLowerCase("ja");
        const completedTask = state.tasks.find((task, index) => (
          (requestedId && taskKey(task, index) === requestedId)
          || (titleQuery && text(task.title, "").toLocaleLowerCase("ja") === titleQuery)
        ));
        await animateTaskExit(completedTask);
      }
      if (data.error) throw new Error(data.error);
      appendMessage("assistant", data.reply || "", data.pending_actions || [], data.development_job_id);
      await loadUniverse();
    } catch (error) {
      appendMessage("assistant", `確認操作に失敗しました: ${error.message}`);
    }
  };

  const checkHealth = async () => {
    try {
      const data = await requestJson("/api/health");
      const chat = data.chat_model || {};
      chatStatusEl.textContent = chat.server_ok ? `接続済み · ${chat.label || chat.model || "Chat"}` : "Chat未接続";
    } catch (_error) {
      chatStatusEl.textContent = "サーバー未接続";
    }
  };

  const sendChat = async (message) => {
    const attachmentIds = window.PetitChatAttachments?.ids() || [];
    const submit = chatFormEl.querySelector('[type="submit"]');
    if (chatPromptBox) {
      chatPromptBox.setBusy(true);
      chatPromptBox.setStatus("think", "考え中…");
      chatPromptBox.fit();
    } else if (submit) {
      submit.disabled = true;
    }
    window.PetitChatAttachments?.lock(true);
    const requestId = randomId();
    appendMessage("user", message + (attachmentIds.length ? `\n[画像 ${attachmentIds.length}枚]` : ""));
    const workCommand = attachmentIds.length ? null : classifyWorkCommand(message);
    if (workCommand) {
      try { await handleWorkCommand(workCommand); }
      finally {
        if (chatPromptBox) {
          chatPromptBox.setBusy(false);
          chatPromptBox.setStatus("done", "完了", 1.4);
        } else if (submit) {
          submit.disabled = false;
        }
        window.PetitChatAttachments?.lock(false);
      }
      return;
    }
    const pending = appendMessage("assistant", "考え中…");
    pending.classList.add("is-loading");
    const streamCtrl = window.PetitChatMotion
      ? window.PetitChatMotion.createStreamingController(pending, "考え中…")
      : null;
    let stoppedByUser = false;
    activeChatStopHandler = () => {
      stoppedByUser = true;
      window.PETIT_SESSION?.stopWaiting?.();
      streamCtrl?.finish();
      pending.classList.remove("is-loading", "is-streaming");
      const copy = pending.firstElementChild;
      if (copy) copy.textContent = "待機を停止しました（依頼はCoreで継続しています）。";
      else pending.textContent = "待機を停止しました（依頼はCoreで継続しています）。";
      chatPromptBox?.setBusy(false);
      chatPromptBox?.setStatus("stopped", "待機を停止しました", 2.4);
    };
    try {
      if (state.workSession?.awaiting_response_since && state.workSessionId) {
        const session = await workSessionRequest(`/${encodeURIComponent(state.workSessionId)}/respond`);
        applyWorkSession(session, { notifyAutoStop: false });
      }
      const data = await window.PETIT_SESSION.send({ message, attachment_ids: attachmentIds,
        request_id: requestId, conversation_mode: window.PetitVoiceConversation?.active() ? "voice" : "text" }, requestJson,
        (progress) => {
          if (stoppedByUser) return;
          if (chatPromptBox && progress.label) {
            chatPromptBox.setStatus("think", progress.label);
          }
          if (streamCtrl) {
            if (progress.text) streamCtrl.updateDraft(progress.text);
            else streamCtrl.setPhase(progress.label);
          } else {
            const copy = pending.firstElementChild;
            if (copy) {
              if (progress.text && window.PetitMarkdown) {
                copy.classList.add("petit-markdown");
                copy.innerHTML = window.PetitMarkdown.render(progress.text);
              } else {
                copy.classList.remove("petit-markdown");
                copy.textContent = progress.text || progress.label;
              }
            }
          }
          pending.classList.toggle("is-loading", !progress.text);
          pending.classList.toggle("is-streaming", Boolean(progress.text));
          messagesEl.scrollTop = messagesEl.scrollHeight;
        });
      if (data.error) throw new Error(data.error);
      window.PetitChatAttachments?.complete(attachmentIds);
      streamCtrl?.finish();
      pending.remove();
      appendMessage("assistant", data.reply || "", data.pending_actions || [], data.development_job_id);
      state.history.push({ role: "user", content: message }, { role: "assistant", content: data.reply || "" });
      if (data.used_tools?.some((item) => item.name === "delegate_to_agent")) void window.PetitDelegations?.refresh();
      chatPromptBox?.setStatus("done", "応答完了", 1.8);
      await loadUniverse();
    } catch (error) {
      streamCtrl?.finish();
      pending.classList.remove("is-loading", "is-streaming");
      if (stoppedByUser) {
        const copy = pending.firstElementChild;
        if (copy) copy.textContent = "待機を停止しました（依頼はCoreで継続しています）。";
        else pending.textContent = "待機を停止しました（依頼はCoreで継続しています）。";
      } else {
        pending.classList.add("message--error");
        pending.textContent = `通信に失敗しました: ${error.message}`;
        if (!chatInputEl.value) {
          chatInputEl.value = message;
          chatPromptBox?.fit();
        }
        chatPromptBox?.setStatus("error", "通信エラー", 2.8);
      }
    } finally {
      activeChatStopHandler = null;
      if (chatPromptBox) {
        chatPromptBox.setBusy(false);
        chatPromptBox.fit();
      } else if (submit) {
        submit.disabled = false;
      }
      window.PetitChatAttachments?.lock(false);
    }
  };

  chatFormEl?.addEventListener("submit", (event) => {
    event.preventDefault();
    const message = String(chatInputEl.value || "").trim();
    const busyOrDisabled = chatPromptBox ? chatPromptBox.isBusy() : chatFormEl.querySelector('[type="submit"]').disabled;
    if (busyOrDisabled || (window.PetitChatAttachments && !window.PetitChatAttachments.ready())) return;
    if (!message && !window.PetitChatAttachments?.ids().length) return;
    chatInputEl.value = "";
    chatPromptBox?.fit();
    sendChat(message);
  });

  let univComposing = false;
  let univComposeTimer = null;

  chatInputEl?.addEventListener("compositionstart", () => {
    univComposing = true;
    if (univComposeTimer) clearTimeout(univComposeTimer);
  });
  chatInputEl?.addEventListener("compositionend", () => {
    univComposing = true;
    if (univComposeTimer) clearTimeout(univComposeTimer);
    univComposeTimer = setTimeout(() => {
      univComposing = false;
    }, 50);
  });

  chatInputEl?.addEventListener("keydown", (event) => {
    if (chatInputEl.dataset.petitChatInputReady === "true" || event.defaultPrevented) return;
    if (event.key !== "Enter") return;
    if (event.shiftKey) return;
    const isComposing = event.isComposing || event.keyCode === 229 || univComposing;
    if (!isComposing) {
      event.preventDefault();
      chatFormEl.requestSubmit();
    }
  });

  filters.forEach((button) => button.addEventListener("click", () => {
    state.filter = button.dataset.filter === "low" ? "low" : "high";
    filters.forEach((item) => item.classList.toggle("is-active", item === button));
    renderTaskTable();
  }));

  byId("refresh-universe")?.addEventListener("click", async () => {
    await loadUniverse();
    await pollWorkSession();
  });
  objectiveNodeEl?.addEventListener("click", () => switchView("universe"));
  document.querySelector("[data-life-root]")?.addEventListener("click", () => switchView("universe"));
  focusProjectSelectEl?.addEventListener("change", () => selectProject(focusProjectSelectEl.value));
  byId("focus-project-prev")?.addEventListener("click", () => moveProject(-1));
  byId("focus-project-next")?.addEventListener("click", () => moveProject(1));
  workContinueEl?.addEventListener("click", () => updateWorkSession("respond"));
  workPauseEl?.addEventListener("click", () => updateWorkSession(state.workSession?.status === "paused" ? "resume" : "pause"));
  workEndEl?.addEventListener("click", () => updateWorkSession("end"));

  const workFrequencyEl = byId("work-frequency");
  const workCheckNowEl = byId("work-check-now");
  if (workFrequencyEl) {
    const savedFreq = localStorage.getItem("petit_work_frequency");
    if (savedFreq) workFrequencyEl.value = savedFreq;
    workFrequencyEl.addEventListener("change", () => {
      localStorage.setItem("petit_work_frequency", workFrequencyEl.value);
      showFeedback(`声かけ頻度を${workFrequencyEl.options[workFrequencyEl.selectedIndex]?.text || workFrequencyEl.value}に変更しました。`);
    });
  }

  workCheckNowEl?.addEventListener("click", async () => {
    try {
      await requestJson("/api/notifications/check-now", { method: "POST" });
      showFeedback("PETITに声かけをリクエストしました。");
    } catch (err) {
      showFeedback(`声かけリクエスト失敗: ${err.message}`);
    }
  });

  const chatModelSelectEl = byId("chat-model-select");
  const agentModelSelectEl = byId("agent-model-select");
  const modelRoutingStateEl = byId("model-routing-state");
  let modelRoutingSnapshot = null;

  const renderRouteSelect = (route, selectEl, snapshot) => {
    if (!selectEl || !snapshot || !snapshot.routes || !snapshot.routes[route]) return;
    const routeState = snapshot.routes[route];
    selectEl.replaceChildren();
    for (const option of routeState.options || []) {
      const element = document.createElement("option");
      element.value = option.profile;
      element.textContent = `${option.label || option.profile}${option.provider ? ` (${option.provider})` : ""}`;
      element.disabled = !option.configured;
      selectEl.appendChild(element);
    }
    selectEl.value = routeState.selected;
  };

  const renderModelRouting = (snapshot) => {
    modelRoutingSnapshot = snapshot;
    renderRouteSelect("chat", chatModelSelectEl, snapshot);
    renderRouteSelect("agent", agentModelSelectEl, snapshot);
  };

  const loadModelRouting = async () => {
    if (!chatModelSelectEl || !agentModelSelectEl) return;
    try {
      const data = await requestJson("/api/model-routing");
      if (data) renderModelRouting(data);
      if (modelRoutingStateEl) modelRoutingStateEl.textContent = "";
    } catch (e) {
      if (modelRoutingStateEl) modelRoutingStateEl.textContent = "モデル設定を取得できません";
    }
  };

  const updateModelRouting = async (route, profile) => {
    if (!modelRoutingStateEl) return;
    const previous = modelRoutingSnapshot && modelRoutingSnapshot.selections
      ? modelRoutingSnapshot.selections[route]
      : "local";
    modelRoutingStateEl.textContent = "切り替え中…";
    try {
      const data = await requestJson("/api/model-routing", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ [route]: profile }),
      });
      renderModelRouting(data);
      const active = data.routes[route].active;
      modelRoutingStateEl.textContent = `${route === "chat" ? "Chat" : "Agent"}を${active.label || profile}へ切替済み`;
      void checkHealth();
    } catch (e) {
      const selectEl = route === "chat" ? chatModelSelectEl : agentModelSelectEl;
      if (selectEl) selectEl.value = previous;
      modelRoutingStateEl.textContent = "切り替え失敗: " + e.message;
    }
  };

  chatModelSelectEl?.addEventListener("change", () => updateModelRouting("chat", chatModelSelectEl.value));
  agentModelSelectEl?.addEventListener("change", () => updateModelRouting("agent", agentModelSelectEl.value));

  window.addEventListener("petit:panel-change", () => renderCurrentDetail());

  window.setInterval(() => {
    renderActive();
    if (Date.now() - lastWorkSessionPollAt >= 15000) {
      lastWorkSessionPollAt = Date.now();
      void pollWorkSession();
    }
  }, 1000);

  const restoreHistory = async () => {
    isRestoringHistory = true;
    try {
      const data = await requestJson(`/api/conversations?limit=10&session_id=${encodeURIComponent(state.sessionId)}`);
      const rows = data.conversations || [];

      state.history = [];
      for (const row of rows) {
        if (row.user_text) {
          appendMessage("user", row.user_text);
          state.history.push({ role: "user", content: row.user_text });
        }
        if (row.assistant_text) {
          appendMessage("assistant", row.assistant_text, [], row.development_job_id);
          state.history.push({ role: "assistant", content: row.assistant_text });
        }
      }
      try {
        const snapshot = await requestJson('/api/threads/' + encodeURIComponent(state.sessionId) + '/snapshot');
        if (snapshot.pending_actions?.length) appendMessage('assistant', '', snapshot.pending_actions);
        return rows.length > 0 || snapshot.pending_actions?.length > 0;
      } catch { return rows.length > 0; }
    } catch (_error) {
      return false;
    } finally {
      isRestoringHistory = false;
    }
  };

  const setupChatLogDialog = () => {
    const dialog = byId("chat-log-dialog");
    if (!dialog) return;

    const outputEl = byId("chat-log-output");
    const copyBtn = byId("chat-log-copy");
    const statusEl = byId("chat-log-status");
    const scopeCheckbox = byId("chat-log-full-history");
    const formatButtons = dialog.querySelectorAll("[data-log-format]");
    const closeButtons = dialog.querySelectorAll("[data-log-close]");

    let currentFormat = "json";
    let cachedRows = null;
    let statusTimer = null;

    const showStatus = (text) => {
      if (!statusEl) return;
      statusEl.textContent = text;
      clearTimeout(statusTimer);
      statusTimer = setTimeout(() => {
        statusEl.textContent = "";
      }, 2500);
    };

    const fetchLogs = async (fullHistory = false) => {
      try {
        const query = fullHistory
          ? "/api/conversations?limit=100"
          : `/api/conversations?limit=100&session_id=${encodeURIComponent(state.sessionId)}`;
        const data = await requestJson(query);
        return data.conversations || [];
      } catch (_err) {
        return [];
      }
    };

    const buildRecords = (dbRows, fullHistory = false) => {
      const records = [];
      for (const row of dbRows) {
        if (row.user_text) {
          records.push({
            role: "user",
            content: row.user_text,
            timestamp: row.timestamp || null,
            ...(fullHistory && row.session_id ? { session_id: row.session_id } : {}),
          });
        }
        if (row.assistant_text) {
          let tools = [];
          if (row.used_tools) {
            try {
              tools = typeof row.used_tools === "string" ? JSON.parse(row.used_tools) : row.used_tools;
            } catch (_e) {
              tools = [String(row.used_tools)];
            }
          }
          records.push({
            role: "assistant",
            content: row.assistant_text,
            timestamp: row.timestamp || null,
            ...(tools && tools.length ? { used_tools: tools } : {}),
            ...(fullHistory && row.session_id ? { session_id: row.session_id } : {}),
          });
        }
      }

      if (!fullHistory) {
        if (!records.length && state.history.length) {
          for (const item of state.history) {
            records.push({
              role: item.role,
              content: item.content,
            });
          }
        } else if (state.history.length > records.length) {
          const diff = state.history.slice(records.length);
          for (const item of diff) {
            records.push({
              role: item.role,
              content: item.content,
            });
          }
        }
      }

      return records;
    };

    const formatLogs = (records, format) => {
      if (!records.length) {
        return format === "json" ? "[]" : "会話ログはありません。";
      }

      if (format === "json") {
        return JSON.stringify(records, null, 2);
      }

      return records.map((record) => {
        const roleLabel = record.role === "user" ? "User" : "Assistant";
        const header = record.timestamp
          ? `[${record.timestamp}] ${roleLabel}:`
          : `${roleLabel}:`;
        let text = `${header}\n${record.content}`;
        if (record.used_tools && record.used_tools.length) {
          text += `\n(Tools: ${record.used_tools.join(", ")})`;
        }
        return text;
      }).join("\n\n");
    };

    const render = async () => {
      if (!outputEl) return;
      outputEl.value = "読み込み中…";
      const fullHistory = Boolean(scopeCheckbox?.checked);
      cachedRows = await fetchLogs(fullHistory);
      const records = buildRecords(cachedRows, fullHistory);
      outputEl.value = formatLogs(records, currentFormat);
    };

    const open = async () => {
      if (typeof dialog.showModal === "function") {
        if (!dialog.open) dialog.showModal();
      } else {
        dialog.setAttribute("open", "");
      }
      await render();
    };

    const close = () => {
      if (typeof dialog.close === "function") {
        if (dialog.open) dialog.close();
      } else {
        dialog.removeAttribute("open");
      }
    };

    window.PetitChatLog = {
      open,
      close,
      render,
    };

    document.addEventListener("click", (event) => {
      const target = event.target instanceof Element ? event.target.closest("#chat-export-log-btn, [data-open-chat-log]") : null;
      if (target) {
        event.preventDefault();
        open();
      }
    });

    closeButtons.forEach((btn) => {
      btn.addEventListener("click", close);
    });

    dialog.addEventListener("click", (event) => {
      if (event.target === dialog) close();
    });

    formatButtons.forEach((btn) => {
      btn.addEventListener("click", () => {
        const format = btn.dataset.logFormat || "json";
        currentFormat = format;
        formatButtons.forEach((b) => {
          b.setAttribute("aria-pressed", String(b.dataset.logFormat === format));
        });
        const fullHistory = Boolean(scopeCheckbox?.checked);
        const records = buildRecords(cachedRows || [], fullHistory);
        outputEl.value = formatLogs(records, currentFormat);
      });
    });

    scopeCheckbox?.addEventListener("change", async () => {
      await render();
    });

    outputEl?.addEventListener("focus", () => {
      outputEl.select();
    });

    copyBtn?.addEventListener("click", async () => {
      const textToCopy = outputEl?.value || "";
      if (!textToCopy) {
        showStatus("コピーするログがありません");
        return;
      }
      try {
        if (navigator.clipboard?.writeText) {
          await navigator.clipboard.writeText(textToCopy);
          showStatus("クリップボードにコピーしました");
          return;
        }
      } catch (_e) {
        // fallback
      }
      try {
        outputEl.select();
        const success = document.execCommand("copy");
        showStatus(success ? "クリップボードにコピーしました" : "手動でコピーしてください");
      } catch (_e) {
        showStatus("手動でコピーしてください");
      }
    });
  };

  const initialize = async () => {
    checkHealth();
    const startIdleUsageWindows = () => {
      if (document.hidden) return;
      void fetch("/api/coding/usage/start-idle-windows", {
        method: "POST",
        headers: { "X-Petit-Request": "1" },
      }).catch(() => {});
    };
    document.addEventListener("visibilitychange", startIdleUsageWindows);
    startIdleUsageWindows();
    setupChatLogDialog();
    await loadModelRouting();
    await restoreHistory();
    void window.PetitDelegations?.attach({
      threadId: () => state.sessionId,
      append: (report, actions) => {
        appendMessage("assistant", report, actions);
        state.history.push({ role: "assistant", content: report });
      },
    });
    await loadUniverse();
    await restoreWorkSession();
  };

  initialize();
})();
