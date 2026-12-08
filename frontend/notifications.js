"use strict";

(() => {
  const isUniverse = Boolean(document.querySelector(".universe-shell"));
  const toggleButton = document.getElementById("notification-toggle");
  const panel = document.getElementById("notification-panel")
    || document.querySelector(".settings-card--notifications")
    || document.querySelector("[data-view-panel=\"reminders\"]")
    || document.querySelector("[data-view-panel=\"settings\"]");
  const state = document.getElementById("notification-state");
  const enableButton = document.getElementById("notification-enable");
  const testButton = document.getElementById("notification-test");
  const disableButton = document.getElementById("notification-disable");
  const categories = document.getElementById("notification-categories");
  const refreshButton = document.getElementById("notification-refresh");
  const resolveAllButton = document.getElementById("notification-resolve-all");
  const unreadBadge = document.getElementById("notification-unread");
  const eventList = document.getElementById("notification-list");
  const eventEmpty = document.getElementById("notification-empty");
  const taskPanel = document.getElementById("task-panel");
  const taskClose = document.getElementById("task-close");
  const taskForm = document.getElementById("task-form");
  const taskState = document.getElementById("task-state");
  const taskComplete = document.getElementById("task-complete");
  if (
    (!isUniverse && !toggleButton) || !panel || !state || !enableButton || !testButton || !disableButton ||
    !categories || !refreshButton || !unreadBadge || !eventList || !eventEmpty ||
    (!isUniverse && (!taskPanel || !taskClose || !taskForm || !taskState || !taskComplete))
  ) return;
  if (window.__PETIT_NOTIFICATIONS_INITIALIZED) return;
  window.__PETIT_NOTIFICATIONS_INITIALIZED = true;

  let serverStatus = null;
  const desktop = window.petitNotifications;
  let desktopStatus = null;
  let registration = null;
  let subscription = null;
  let unreadCount = 0;
  let eventState = "open";
  let activeTaskId = null;
  let activeNotificationId = null;
  let activeTask = null;

  const ensureServiceWorker = () => {
    if (!("serviceWorker" in navigator)) return Promise.resolve(null);
    if (!window.__PETIT_SERVICE_WORKER_PROMISE) {
      window.__PETIT_SERVICE_WORKER_PROMISE = navigator.serviceWorker
        .register("/service-worker.js", { scope: "/" });
    }
    return window.__PETIT_SERVICE_WORKER_PROMISE;
  };

  function isSupported() {
    return "serviceWorker" in navigator && "PushManager" in window && "Notification" in window;
  }

  function isStandalone() {
    return window.matchMedia("(display-mode: standalone)").matches || window.navigator.standalone === true;
  }

  function setState(message, error = false) {
    state.textContent = message;
    state.classList.toggle("notification-panel__state--error", error);
  }

  function setTaskState(message, error = false) {
    taskState.textContent = message;
    taskState.classList.toggle("task-panel__state--error", error);
  }

  function setBusy(busy) {
    enableButton.disabled = busy || Boolean(desktop && desktopStatus?.enabled);
    testButton.disabled = busy || !(desktop ? desktopStatus?.enabled : subscription);
    disableButton.disabled = busy || !(desktop ? desktopStatus?.enabled : subscription);
    refreshButton.disabled = busy;
    for (const input of categories.querySelectorAll("input")) input.disabled = busy;
  }

  function urlBase64ToUint8Array(value) {
    const padding = "=".repeat((4 - value.length % 4) % 4);
    const base64 = (value + padding).replace(/-/g, "+").replace(/_/g, "/");
    const raw = atob(base64);
    return Uint8Array.from([...raw].map((character) => character.charCodeAt(0)));
  }

  async function fetchJson(url, options = {}) {
    const response = await fetch(url, { cache: "no-store", ...options });
    const data = await response.json().catch(() => ({}));
    if (!response.ok || data.error) throw new Error(data.error || `HTTP ${response.status}`);
    return data;
  }

  function renderCategories(status) {
    categories.replaceChildren();
    const preferences = status.preferences || {};
    for (const item of status.categories || []) {
      const label = document.createElement("label");
      label.className = "notification-category";
      const input = document.createElement("input");
      input.type = "checkbox";
      input.dataset.category = item.id;
      input.checked = Boolean(preferences[item.id]);
      const text = document.createElement("span");
      text.textContent = item.label;
      label.append(input, text);
      categories.appendChild(label);
      input.addEventListener("change", savePreferences);
    }
  }

  function renderStatus() {
    if (desktop) {
      enableButton.textContent = "Desktop通知を有効にする";
      disableButton.textContent = "このPCの通知を停止";
      enableButton.disabled = Boolean(desktopStatus?.enabled);
      enableButton.hidden = Boolean(desktopStatus?.enabled);
      disableButton.hidden = !desktopStatus?.enabled;
      testButton.disabled = disableButton.disabled = !desktopStatus?.enabled;
      const label = desktopStatus?.mode === "native" ? "OS通知" : "画面のすみに声かけ";
      setState(desktopStatus?.error || (desktopStatus?.enabled ? `${label}が有効です。${desktopStatus?.mode === "native" ? (desktopStatus.sound ? "通知音ON。" : "通知音OFF。") + "OSの通知許可・集中モードと実際の受信は通知テストで確認してください。" : "このモードは無音です。"} 必要な種類をONにしてください。Desktop設定で出し方を変更できます。` : "Desktop通知はOFFです。有効にするとVAPIDの設定なしで受け取れます。"), Boolean(desktopStatus?.error));
      if (unreadBadge) unreadBadge.textContent = String(unreadCount);
      if (unreadBadge) unreadBadge.hidden = unreadCount < 1;
      return;
    }
    const supported = isSupported();
    const subscribed = Boolean(subscription);
    if (toggleButton) {
      toggleButton.textContent = unreadCount > 0 ? `通知 ${unreadCount}` : (subscribed ? "通知 ON" : "通知");
      toggleButton.classList.toggle("notification-toggle--on", subscribed || unreadCount > 0);
      toggleButton.setAttribute("aria-pressed", String(subscribed));
    }
    unreadBadge.textContent = unreadCount > 0 ? `${unreadCount}件未読` : "未読なし";
    unreadBadge.classList.toggle("notification-panel__badge--active", unreadCount > 0);
    enableButton.hidden = subscribed;
    disableButton.hidden = !subscribed;
    testButton.disabled = !subscribed;

    if (!supported) {
      setState("このブラウザはWeb Pushに対応していません。通知履歴は利用できます。", true);
      enableButton.disabled = true;
      return;
    }

    const permission = Notification.permission;
    if (!serverStatus?.configured) {
      setState("通知履歴は利用できます。Push配信にはサーバー側のVAPID設定が必要です。");
      enableButton.disabled = true;
      return;
    }
    if (!serverStatus?.dependency_available) {
      setState("通知履歴は利用できます。Push配信にはpywebpushが必要です。", true);
      enableButton.disabled = true;
      return;
    }
    if (permission === "denied") {
      setState("Push通知がブラウザ設定で拒否されています。通知履歴は利用できます。", true);
      enableButton.disabled = true;
      return;
    }
    if (subscribed) {
      setState("この端末はPush通知を受け取れます。必要な種類だけONにしてください。");
      return;
    }
    if (/iPhone|iPad|iPod/.test(navigator.userAgent) && !isStandalone()) {
      setState("iPhoneでPush通知を使う場合はPETITをホーム画面に追加してください。");
      return;
    }
    setState("Push通知は未設定です。通知履歴はこの画面に残ります。");
  }

  function formatTimestamp(value) {
    if (!value) return "";
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return value;
    return new Intl.DateTimeFormat("ja-JP", {
      month: "numeric",
      day: "numeric",
      hour: "2-digit",
      minute: "2-digit",
    }).format(date);
  }

  function updateResolveAllButton(events) {
    if (!resolveAllButton) return;
    const isOpenTab = eventState === "open";
    resolveAllButton.hidden = !isOpenTab;
    resolveAllButton.disabled = !isOpenTab || !Array.isArray(events) || events.length === 0;
  }

  function renderEvents(events) {
    eventList.replaceChildren();
    eventEmpty.hidden = events.length > 0;
    updateResolveAllButton(events);
    for (const item of events) {
      const article = document.createElement("article");
      article.className = "notification-item";
      article.classList.toggle("notification-item--unread", !item.read);

      const open = document.createElement("button");
      open.type = "button";
      open.className = "notification-item__open";
      const heading = document.createElement("strong");
      heading.textContent = item.title;
      const body = document.createElement("span");
      body.textContent = item.body;
      const meta = document.createElement("small");
      meta.textContent = `${formatTimestamp(item.created_at)}${item.delivery_status ? ` · ${item.delivery_status}` : ""}`;
      open.append(heading, body, meta);
      open.addEventListener("click", () => openEvent(item));

      const resolve = document.createElement("button");
      resolve.type = "button";
      resolve.className = "notification-item__resolve";
      resolve.textContent = item.resolved ? "未解決に戻す" : "解決";
      resolve.addEventListener("click", async () => {
        resolve.disabled = true;
        try {
          await patchEvent(item.id, { resolved: !item.resolved });
          await loadEvents();
        } catch (error) {
          setState(`通知を解決済みにできませんでした: ${error.message}`, true);
        }
      });

      article.append(open, resolve);
      eventList.appendChild(article);
    }
  }

  async function loadEvents() {
    const data = await fetchJson(`/api/notifications/events?state=${encodeURIComponent(eventState)}&limit=50`);
    unreadCount = Number(data.unread_count || 0);
    renderEvents(data.events || []);
    renderStatus();
  }

  async function patchEvent(eventId, changes) {
    return fetchJson(`/api/notifications/events/${encodeURIComponent(eventId)}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(changes),
    });
  }

  async function resolveAllEvents() {
    if (!resolveAllButton || resolveAllButton.disabled) return;
    resolveAllButton.disabled = true;
    try {
      const result = await fetchJson("/api/notifications/events/resolve-all", {
        method: "POST",
      });
      const count = Number(result.resolved_count || 0);
      setState(count > 0 ? `${count}件の通知を解決済みにしました。` : "未解決の通知はありません。");
      await loadEvents();
    } catch (error) {
      setState(`通知を一括解決できませんでした: ${error.message}`, true);
      await loadEvents().catch(() => undefined);
    }
  }

  async function openEvent(item) {
    if (!item.read) {
      await patchEvent(item.id, { read: true }).catch(() => undefined);
    }
    if (item.entity_type === "task" && /^\d+$/.test(String(item.entity_id || ""))) {
      if (isUniverse) {
        window.dispatchEvent(new CustomEvent("petit:navigate", { detail: { view: "tasks", taskId: Number(item.entity_id) } }));
        await loadEvents();
        return;
      }
      await openTask(Number(item.entity_id), item.id);
      await loadEvents();
      return;
    }
    if (item.action_url && item.action_url !== "/" && item.action_url !== window.location.pathname) {
      window.location.href = item.action_url;
      return;
    }
    await loadEvents();
  }

  function setField(name, value) {
    const field = taskForm.elements.namedItem(name);
    if (!field) return;
    field.value = value == null ? "" : String(value);
  }

  function ensureSelectValue(name, value) {
    const field = taskForm.elements.namedItem(name);
    if (!(field instanceof HTMLSelectElement) || !value) return;
    if (![...field.options].some((option) => option.value === value)) {
      field.add(new Option(value, value));
    }
    field.value = value;
  }

  function renderTask(task) {
    activeTask = task;
    document.getElementById("task-panel-title").textContent = task.title || "タスク詳細";
    setField("title", task.title);
    ensureSelectValue("status", task.status);
    setField("due_date", task.due_date ? String(task.due_date).slice(0, 10) : "");
    ensureSelectValue("priority", task.priority || "Mid");
    ensureSelectValue("area", task.area || "");
    setField("reason", task.reason || "");
    const source = task.source === "notion" ? "Notion" : "ローカル";
    const sync = task.sync_status || "synced";
    setTaskState(`${source} · 同期状態: ${sync}${task.sync_error ? ` · ${task.sync_error}` : ""}`, sync === "failed" || sync === "conflict");
    taskComplete.disabled = task.status === "Done";
  }

  async function openTask(taskId, notificationId = null) {
    activeTaskId = Number(taskId);
    activeNotificationId = notificationId == null ? null : Number(notificationId);
    taskPanel.hidden = false;
    taskPanel.setAttribute("aria-hidden", "false");
    setTaskState("タスクを取得中…");
    try {
      const data = await fetchJson(`/api/notifications/tasks/${encodeURIComponent(activeTaskId)}`);
      renderTask(data.task);
      const url = new URL(window.location.href);
      url.searchParams.set("task", String(activeTaskId));
      if (activeNotificationId != null) url.searchParams.set("notification", String(activeNotificationId));
      history.replaceState(null, "", `${url.pathname}${url.search}${url.hash}`);
    } catch (error) {
      setTaskState(`タスクを開けませんでした: ${error.message}`, true);
    }
  }

  function closeTask() {
    activeTaskId = null;
    activeNotificationId = null;
    activeTask = null;
    taskPanel.hidden = true;
    taskPanel.setAttribute("aria-hidden", "true");
    const url = new URL(window.location.href);
    url.searchParams.delete("task");
    url.searchParams.delete("notification");
    history.replaceState(null, "", `${url.pathname}${url.search}${url.hash}`);
  }

  function taskPayload() {
    const data = new FormData(taskForm);
    const payload = {
      title: String(data.get("title") || "").trim(),
      status: String(data.get("status") || "").trim(),
      priority: String(data.get("priority") || "").trim(),
      reason: String(data.get("reason") || "").trim(),
      notification_id: activeNotificationId,
      resolve_notification: true,
    };
    const area = String(data.get("area") || "").trim();
    if (area) payload.area = area;
    const dueDate = String(data.get("due_date") || "").trim();
    if (dueDate || !activeTask?.due_date) payload.due_date = dueDate;
    return payload;
  }

  async function saveTask(event) {
    event.preventDefault();
    if (activeTaskId == null) return;
    const submit = taskForm.querySelector('button[type="submit"]');
    submit.disabled = true;
    setTaskState("更新中…");
    try {
      const result = await fetchJson(`/api/notifications/tasks/${encodeURIComponent(activeTaskId)}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(taskPayload()),
      });
      renderTask(result.task || activeTask);
      activeNotificationId = null;
      setTaskState(`更新しました。同期状態: ${result.sync_status || result.task?.sync_status || "synced"}`);
      await loadEvents();
    } catch (error) {
      setTaskState(`更新できませんでした: ${error.message}`, true);
    } finally {
      submit.disabled = false;
    }
  }

  async function completeTask() {
    if (activeTaskId == null) return;
    taskComplete.disabled = true;
    setTaskState("完了にしています…");
    try {
      const result = await fetchJson(`/api/notifications/tasks/${encodeURIComponent(activeTaskId)}/complete`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          notification_id: activeNotificationId,
          resolve_notification: true,
        }),
      });
      renderTask(result.task || activeTask);
      activeNotificationId = null;
      setTaskState(`完了にしました。同期状態: ${result.sync_status || result.task?.sync_status || "synced"}`);
      await loadEvents();
    } catch (error) {
      taskComplete.disabled = false;
      setTaskState(`完了にできませんでした: ${error.message}`, true);
    }
  }

  async function loadStatus() {
    if (desktop) desktopStatus = await desktop.read();
    if (!desktop && isSupported()) {
      try {
        // Do not install or wait for a Service Worker during page startup.
        // An existing registration is enough to restore the local subscription;
        // a first install is performed only from the explicit Enable action.
        registration = await navigator.serviceWorker.getRegistration("/");
        subscription = registration ? await registration.pushManager.getSubscription() : null;
      } catch (error) {
        registration = null;
        subscription = null;
      }
    }
    serverStatus = await fetchJson("/api/notifications/status");
    renderCategories(serverStatus);
    await loadEvents();
    renderStatus();
  }

  async function enableNotifications() {
    if (desktop) {
      setBusy(true);
      try {
        const preferences = { ...(serverStatus?.preferences || {}), work_session: true };
        const data = await fetchJson("/api/notifications/preferences", { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ preferences }) });
        serverStatus.preferences = data.preferences;
        desktopStatus = await desktop.enable(true); renderCategories(serverStatus); renderStatus();
      } catch (error) { setState(`Desktop通知を有効にできませんでした: ${error.message}`, true); }
      finally { setBusy(false); }
      return;
    }
    // CRITICAL: Request permission at the absolute top of user gesture handler
    // to prevent mobile Safari/Chrome from discarding user activation
    let permissionPromise = null;
    if ("Notification" in window && Notification.permission === "default") {
      try {
        permissionPromise = Notification.requestPermission();
      } catch (err) {
        // Fallback for older callback-based requestPermission
        permissionPromise = new Promise((resolve) => Notification.requestPermission(resolve));
      }
    }

    setBusy(true);
    try {
      if (/iPhone|iPad|iPod/.test(navigator.userAgent) && !isStandalone()) {
        throw new Error("iOSでPush通知を受信するには、Safariの共有メニューから『ホーム画面に追加』して起動してください。");
      }
      if (!serverStatus?.configured) throw new Error("VAPID設定が未設定です");

      let permission = Notification.permission;
      if (permissionPromise) {
        permission = await permissionPromise;
      }
      if (permission !== "granted") {
        throw new Error("通知許可が提示されないか、拒否されました。端末の設定画面で通知を許可してください。");
      }

      if (!registration) {
        registration = await ensureServiceWorker();
        await navigator.serviceWorker.ready;
      }

      subscription = await registration.pushManager.subscribe({
        userVisibleOnly: true,
        applicationServerKey: urlBase64ToUint8Array(serverStatus.public_key),
      });

      await fetchJson("/api/notifications/subscriptions", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(subscription.toJSON()),
      });

      const workSessionPreference = categories.querySelector('input[data-category="work_session"]');
      if (workSessionPreference && !workSessionPreference.checked) {
        workSessionPreference.checked = true;
        const preferences = {};
        for (const input of categories.querySelectorAll("input[data-category]")) {
          preferences[input.dataset.category] = input.checked;
        }
        const data = await fetchJson("/api/notifications/preferences", {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ preferences }),
        });
        serverStatus.preferences = data.preferences;
      }
      setState("Push通知と作業セッションの声かけを有効にしました。テスト通知で確認できます。");
    } catch (error) {
      setState(`Push通知を有効にできませんでした: ${error.message}`, true);
    } finally {
      setBusy(false);
      renderStatus();
    }
  }

  async function disableNotifications() {
    if (desktop) {
      setBusy(true);
      try { desktopStatus = await desktop.enable(false); renderStatus(); }
      catch (error) { setState(`通知を停止できませんでした: ${error.message}`, true); }
      finally { setBusy(false); }
      return;
    }
    if (!subscription) return;
    setBusy(true);
    try {
      const endpoint = subscription.endpoint;
      await fetchJson("/api/notifications/subscriptions", {
        method: "DELETE",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ endpoint }),
      });
      await subscription.unsubscribe();
      subscription = null;
      setState("この端末のPush通知を解除しました。通知履歴は残ります。");
    } catch (error) {
      setState(`Push通知を解除できませんでした: ${error.message}`, true);
    } finally {
      setBusy(false);
      renderStatus();
    }
  }

  async function savePreferences() {
    const preferences = {};
    for (const input of categories.querySelectorAll("input[data-category]")) {
      preferences[input.dataset.category] = input.checked;
    }
    setBusy(true);
    try {
      const data = await fetchJson("/api/notifications/preferences", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ preferences }),
      });
      serverStatus.preferences = data.preferences;
      setState(desktop ? "Desktopで通知する種類を保存しました。" : "Push通知する種類を保存しました。");
    } catch (error) {
      setState(`通知設定を保存できませんでした: ${error.message}`, true);
    } finally {
      setBusy(false);
      renderStatus();
    }
  }

  async function sendTestNotification() {
    if (desktop) {
      setBusy(true);
      try {
        const result = await desktop.test();
        desktopStatus = result;
        setState(result.message, Boolean(result.error));
        if (!result.error) window.PetitMascotWeb?.notify?.("テスト通知だよ！");
      }
      catch (error) { setState(`通知テストに失敗しました: ${error.message}`, true); }
      finally { setBusy(false); }
      return;
    }
    setBusy(true);
    try {
      const result = await fetchJson("/api/notifications/test", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({}),
      });
      setState(`テスト通知を${result.sent}件送信しました。`);
      window.PetitMascotWeb?.notify?.("テスト通知だよ！");
      await loadEvents();
    } catch (error) {
      setState(`テスト通知に失敗しました: ${error.message}`, true);
      await loadEvents().catch(() => undefined);
    } finally {
      setBusy(false);
      renderStatus();
    }
  }

  toggleButton?.addEventListener("click", () => {
    panel.hidden = !panel.hidden;
    toggleButton.setAttribute("aria-expanded", String(!panel.hidden));
    if (!panel.hidden) loadEvents().catch((error) => setState(error.message, true));
  });
  enableButton.addEventListener("click", enableNotifications);
  disableButton.addEventListener("click", disableNotifications);
  testButton.addEventListener("click", sendTestNotification);
  refreshButton.addEventListener("click", () => loadEvents().catch((error) => setState(error.message, true)));
  resolveAllButton?.addEventListener("click", resolveAllEvents);
  for (const button of panel.querySelectorAll("[data-notification-state]")) {
    button.addEventListener("click", () => {
      eventState = button.dataset.notificationState || "open";
      for (const item of panel.querySelectorAll("[data-notification-state]")) {
        item.classList.toggle("notification-filter--active", item === button);
      }
      loadEvents().catch((error) => setState(error.message, true));
    });
  }
  taskClose?.addEventListener("click", closeTask);
  taskPanel?.querySelector("[data-task-close]")?.addEventListener("click", closeTask);
  taskForm?.addEventListener("submit", saveTask);
  taskComplete?.addEventListener("click", completeTask);

  loadStatus().then(async () => {
    const params = new URLSearchParams(window.location.search);
    const notificationId = params.get("notification");
    // A notification that names its own destination (e.g. a Develop thread) keeps it; others open the list.
    const requestedView = params.get("view");
    if (isUniverse && (requestedView === "notifications" || (notificationId && !requestedView))) {
      window.dispatchEvent(new CustomEvent("petit:navigate", { detail: { view: "reminders" } }));
    }
    if (notificationId && /^\d+$/.test(notificationId)) {
      await patchEvent(Number(notificationId), { read: true }).catch(() => undefined);
    }
    const taskId = params.get("task");
    if (taskId && /^\d+$/.test(taskId)) {
      await openTask(Number(taskId), notificationId && /^\d+$/.test(notificationId) ? Number(notificationId) : null);
    }
    await loadEvents();
  }).catch((error) => {
    setState(`通知状態を取得できませんでした: ${error.message}`, true);
    renderStatus();
  });

  window.addEventListener("petit:navigate", (event) => {
    if (event.detail?.view === "reminders") {
      loadEvents().catch(() => undefined);
    }
  });
})();
